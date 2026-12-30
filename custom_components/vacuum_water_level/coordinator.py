"""Data coordinator for Vacuum Water Level integration.

The coordinator is the runtime owner of all model mutation. It subscribes to
state changes for configured companion entities, tracks cleaning area and mop
wash consumption incrementally in real time, learns physical reserves from
hardware warnings, and resets/calibrates tanks strictly on confirmed hardware
clearances or explicit manual actions.
"""

from __future__ import annotations

import logging
from datetime import datetime, timezone
from typing import Any

from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.event import async_track_state_change_event
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator

from .const import (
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
    DEFAULT_CLEAN_TANK_CAPACITY,
    DEFAULT_DIRTY_TANK_CAPACITY,
    DEFAULT_WASTE_FULL_THRESHOLD,
    DEFAULT_WATER_LOW_THRESHOLD,
    MIN_USAGE_RATIO_FOR_RESERVE,
    UNAVAILABLE_STATES,
)
from .detection import (
    detect_cleaning,
    detect_mop_washing,
    detect_refill,
    detect_waste_empty,
    detect_waste_full,
    detect_water_low,
    is_presence_attachment_entity,
    parse_clean_water_sensor,
    parse_dirty_water_sensor,
    parse_dock_error_clean,
    parse_dock_error_dirty,
)
from .discovery import (
    get_area_m2_state,
    get_bool_state,
    get_entity_state,
    get_str_state,
)
from .learning import (
    ReserveLearning,
    VacuumWaterState,
    WasteModel,
    WaterModel,
    compute_waste_ml,
    compute_waste_pct,
    compute_water_remaining_ml,
    compute_water_remaining_pct,
)
from .storage import VacuumWaterStorage

_LOGGER = logging.getLogger(__name__)

# Maximum plausible single-event area increment (m²) to guard against corrupted sensor spikes
MAX_SINGLE_STEP_AREA_M2 = 500.0


class VacuumWaterLevelCoordinator(DataUpdateCoordinator):
    """Coordinator for a single vacuum's water level tracking."""

    def __init__(
        self,
        hass: HomeAssistant,
        config_entry: Any,
        storage: VacuumWaterStorage,
    ) -> None:
        """Initialize the coordinator."""
        super().__init__(
            hass,
            _LOGGER,
            name=f"Vacuum Water Level ({config_entry.entry_id})",
            update_interval=None,  # Event-driven, not polling
        )
        self.config_entry = config_entry
        self.storage = storage

        # Load models and persisted runtime state
        data = storage.data
        self.water_model = WaterModel.from_dict(data.get("water_model"))
        self.waste_model = WasteModel.from_dict(data.get("waste_model"))
        self.reserve = ReserveLearning.from_dict(data.get("reserve_learning"))
        self.state = VacuumWaterState.from_dict(data.get("runtime_state"))

        # Apply dock-scale defaults for large uncalibrated tanks (>= 1000 mL)
        self.water_model.apply_tank_scale_defaults(self.clean_tank_capacity)
        self.waste_model.apply_tank_scale_defaults(self.dirty_tank_capacity)

        # State change subscriptions
        self._unsub_trackers: list = []

        # Pending manual actions
        self._manual_refill_requested = False
        self._manual_empty_requested = False

        # One-time warning flags for misconfigured presence sensors
        self._warned_clean_attachment = False
        self._warned_dirty_attachment = False

        # Cached companion entity values
        self._cached_cleaning: bool | None = None
        self._cached_status: str | None = None
        self._cached_vacuum_state: str | None = None
        self._cached_area: float | None = None
        self._cached_mop_mode: str | None = None
        self._cached_mop_intensity: str | None = None
        self._cached_dock_error_raw: str | None = None
        self._cached_clean_water_sensor: bool | None = None
        self._cached_dirty_water_sensor: bool | None = None

        # Transient unavailability flags (to prevent false resets during cloud/Wi-Fi blips)
        self._dock_error_unavailable: bool = False
        self._clean_sensor_unavailable: bool = False
        self._dirty_sensor_unavailable: bool = False

        # Previous hardware states for edge transition detection
        self._previous_clean_water_sensor: bool | None = None
        self._previous_dirty_water_sensor: bool | None = None
        self._previous_dock_error_clean: bool | None = None
        self._previous_dock_error_dirty: bool | None = None

        self._last_update_time: datetime | None = None

    @property
    def config(self) -> dict[str, Any]:
        """Return config entry data."""
        return self.config_entry.data

    @property
    def options(self) -> dict[str, Any]:
        """Return config entry options."""
        return self.config_entry.options

    def _get_config(self, key: str, default: Any = None) -> Any:
        """Get a config value, checking options first then data."""
        if key in self.options:
            return self.options[key]
        if key in self.config:
            return self.config[key]
        return default

    @property
    def vacuum_entity_id(self) -> str:
        """Return the vacuum entity ID."""
        return self._get_config(CONF_VACUUM_ENTITY)

    @property
    def clean_tank_capacity(self) -> float:
        """Return clean tank capacity in mL."""
        raw = self._get_config(CONF_CLEAN_TANK_CAPACITY, DEFAULT_CLEAN_TANK_CAPACITY)
        try:
            val = float(
                str(raw).replace(",", "").replace("mL", "").replace("ml", "").strip()
            )
            if 0 < val <= 15.0:
                val *= 1000.0
            return max(val, 10.0)
        except (ValueError, TypeError):
            return float(DEFAULT_CLEAN_TANK_CAPACITY)

    @property
    def dirty_tank_capacity(self) -> float:
        """Return dirty tank capacity in mL."""
        raw = self._get_config(CONF_DIRTY_TANK_CAPACITY, DEFAULT_DIRTY_TANK_CAPACITY)
        try:
            val = float(
                str(raw).replace(",", "").replace("mL", "").replace("ml", "").strip()
            )
            if 0 < val <= 15.0:
                val *= 1000.0
            return max(val, 10.0)
        except (ValueError, TypeError):
            return float(DEFAULT_DIRTY_TANK_CAPACITY)

    @property
    def water_low_threshold(self) -> float:
        """Return water low threshold percentage."""
        return float(
            self._get_config(CONF_WATER_LOW_THRESHOLD, DEFAULT_WATER_LOW_THRESHOLD)
        )

    @property
    def waste_full_threshold(self) -> float:
        """Return waste full threshold percentage."""
        return float(
            self._get_config(CONF_WASTE_FULL_THRESHOLD, DEFAULT_WASTE_FULL_THRESHOLD)
        )

    @property
    def cleaning_entity(self) -> str | None:
        """Return cleaning entity ID."""
        return self._get_config(CONF_CLEANING_ENTITY)

    @property
    def area_entity(self) -> str | None:
        """Return area entity ID."""
        return self._get_config(CONF_AREA_ENTITY)

    @property
    def status_entity(self) -> str | None:
        """Return status entity ID."""
        return self._get_config(CONF_STATUS_ENTITY)

    @property
    def mop_mode_entity(self) -> str | None:
        """Return mop mode entity ID."""
        return self._get_config(CONF_MOP_MODE_ENTITY)

    @property
    def mop_intensity_entity(self) -> str | None:
        """Return mop intensity entity ID."""
        return self._get_config(CONF_MOP_INTENSITY_ENTITY)

    @property
    def dock_error_entity(self) -> str | None:
        """Return dock error entity ID."""
        return self._get_config(CONF_DOCK_ERROR_ENTITY)

    @property
    def clean_water_sensor(self) -> str | None:
        """Return clean water sensor entity ID."""
        return self._get_config(CONF_CLEAN_WATER_SENSOR)

    @property
    def dirty_water_sensor(self) -> str | None:
        """Return dirty water sensor entity ID."""
        return self._get_config(CONF_DIRTY_WATER_SENSOR)

    def _get_current_clean_used(self) -> float:
        """Return total clean water used since last refill (always live)."""
        return max(0.0, float(self.state.water_used_since_refill_ml))

    def _get_current_waste_collected(self) -> float:
        """Return total waste water collected since last empty (always live)."""
        return max(0.0, float(self.state.waste_collected_ml))

    def get_effective_clean_capacity(self) -> float:
        """Return effective clean tank capacity (capacity - reserve)."""
        return self.reserve.effective_clean_capacity(self.clean_tank_capacity)

    def get_effective_dirty_capacity(self) -> float:
        """Return effective dirty tank capacity (capacity - reserve)."""
        return self.reserve.effective_dirty_capacity(self.dirty_tank_capacity)

    def get_water_remaining_pct(self) -> float:
        """Return predicted water remaining percentage."""
        return compute_water_remaining_pct(
            self._get_current_clean_used(),
            self.clean_tank_capacity,
            self.reserve.clean_reserve_ml,
        )

    def get_water_remaining_ml(self) -> float:
        """Return predicted water remaining in mL."""
        return compute_water_remaining_ml(
            self._get_current_clean_used(),
            self.clean_tank_capacity,
            self.reserve.clean_reserve_ml,
        )

    def get_waste_pct(self) -> float:
        """Return predicted waste tank fill percentage."""
        return compute_waste_pct(
            self._get_current_waste_collected(),
            self.dirty_tank_capacity,
            self.reserve.dirty_reserve_ml,
        )

    def get_waste_ml(self) -> float:
        """Return predicted waste tank fill in mL."""
        return compute_waste_ml(
            self._get_current_waste_collected(),
            self.dirty_tank_capacity,
            self.reserve.dirty_reserve_ml,
        )

    def get_water_consumption_rate(self) -> float:
        """Return estimated clean water consumption rate in mL/m²."""
        return self.water_model.get_effective_consumption_rate(
            self._cached_mop_mode,
            self._cached_mop_intensity,
        )

    def get_dirty_water_fill_rate(self) -> float:
        """Return estimated dirty water fill rate in mL/m²."""
        effective_clean = self.get_water_consumption_rate()
        return self.waste_model.get_dirty_fill_rate(effective_clean)

    def get_water_low(self) -> tuple[bool, str]:
        """Return water low state and source (hardware error OR predicted threshold)."""
        dock_error_clean = parse_dock_error_clean(self._cached_dock_error_raw)
        return detect_water_low(
            self._cached_clean_water_sensor,
            dock_error_clean,
            self.get_water_remaining_pct(),
            self.water_low_threshold,
        )

    def get_waste_full(self) -> tuple[bool, str]:
        """Return waste full state and source (hardware error OR predicted threshold)."""
        dock_error_dirty = parse_dock_error_dirty(self._cached_dock_error_raw)
        return detect_waste_full(
            self._cached_dirty_water_sensor,
            dock_error_dirty,
            self.get_waste_pct(),
            self.waste_full_threshold,
        )

    def get_diagnostics(self) -> dict[str, Any]:
        """Return diagnostic data."""
        return {
            "clean_reserve_ml": self.reserve.clean_reserve_ml,
            "dirty_reserve_ml": self.reserve.dirty_reserve_ml,
            "effective_capacity_ml": self.get_effective_clean_capacity(),
            "effective_dirty_capacity_ml": self.get_effective_dirty_capacity(),
            "water_model": self.water_model.to_dict(),
            "waste_model": self.waste_model.to_dict(),
            "reserve_learning": self.reserve.to_dict(),
            "configured_entities": {
                "vacuum_entity": self.vacuum_entity_id,
                "cleaning_entity": self.cleaning_entity,
                "area_entity": self.area_entity,
                "status_entity": self.status_entity,
                "mop_mode_entity": self.mop_mode_entity,
                "mop_intensity_entity": self.mop_intensity_entity,
                "dock_error_entity": self.dock_error_entity,
                "clean_water_sensor": self.clean_water_sensor,
                "dirty_water_sensor": self.dirty_water_sensor,
            },
            "runtime_state": self.state.to_dict(),
            "last_detection_sources": {
                "water_low_source": self.get_water_low()[1],
                "waste_full_source": self.get_waste_full()[1],
            },
        }

    @staticmethod
    def _is_state_unavailable(state: Any) -> bool:
        """Return True if a HA State object is currently unknown or unavailable."""
        if state is None or state.state is None:
            return False
        return str(state.state).lower().strip() in UNAVAILABLE_STATES

    def _refresh_cached_states(self) -> None:
        """Refresh all cached companion entity states safely (unavailable-proof)."""
        # Preserve previous known hardware states for edge transition detection
        if self._cached_clean_water_sensor is not None:
            self._previous_clean_water_sensor = self._cached_clean_water_sensor
        if self._cached_dirty_water_sensor is not None:
            self._previous_dirty_water_sensor = self._cached_dirty_water_sensor

        prev_dock_clean = parse_dock_error_clean(self._cached_dock_error_raw)
        if prev_dock_clean is not None:
            self._previous_dock_error_clean = prev_dock_clean
        prev_dock_dirty = parse_dock_error_dirty(self._cached_dock_error_raw)
        if prev_dock_dirty is not None:
            self._previous_dock_error_dirty = prev_dock_dirty

        # Vacuum state
        vacuum_state = get_entity_state(self.hass, self.vacuum_entity_id)
        if not self._is_state_unavailable(vacuum_state):
            self._cached_vacuum_state = get_str_state(vacuum_state)

        # Cleaning binary sensor
        cleaning_state = get_entity_state(self.hass, self.cleaning_entity)
        if not self._is_state_unavailable(cleaning_state):
            self._cached_cleaning = get_bool_state(cleaning_state)

        # Status sensor
        status_state = get_entity_state(self.hass, self.status_entity)
        if not self._is_state_unavailable(status_state):
            self._cached_status = get_str_state(status_state)

        # Area sensor (auto-converts ft² -> m²; ignores unavailable/unknown)
        area_state = get_entity_state(self.hass, self.area_entity)
        new_area = get_area_m2_state(area_state)
        if new_area is not None:
            self._cached_area = new_area

        # Mop mode
        mop_mode_state = get_entity_state(self.hass, self.mop_mode_entity)
        if not self._is_state_unavailable(mop_mode_state):
            self._cached_mop_mode = get_str_state(mop_mode_state)

        # Mop intensity
        mop_int_state = get_entity_state(self.hass, self.mop_intensity_entity)
        if not self._is_state_unavailable(mop_int_state):
            self._cached_mop_intensity = get_str_state(mop_int_state)

        # Dock error sensor
        dock_err_state = get_entity_state(self.hass, self.dock_error_entity)
        if dock_err_state is not None:
            if self._is_state_unavailable(dock_err_state):
                self._dock_error_unavailable = True
                self._cached_dock_error_raw = None
            else:
                self._dock_error_unavailable = False
                self._cached_dock_error_raw = dock_err_state.state
        else:
            self._dock_error_unavailable = False
            # Only infer dock error from status_entity when status actually carries
            # a water error (never treat normal status like 'charging' as a dock sensor)
            if self._cached_status and (
                parse_dock_error_clean(self._cached_status) is True
                or parse_dock_error_dirty(self._cached_status) is True
                or self.state.clean_warning_latched
                or self.state.dirty_warning_latched
            ):
                self._cached_dock_error_raw = self._cached_status
            else:
                self._cached_dock_error_raw = None

        # Clean water sensor (supports binary_sensor AND string sensor; guards against *_attached)
        if self.clean_water_sensor and is_presence_attachment_entity(
            self.clean_water_sensor
        ):
            if not self._warned_clean_attachment:
                _LOGGER.warning(
                    "Vacuum Water Level: Ignoring '%s' as clean_water_sensor because it "
                    "is a tank attachment/presence sensor (on = attached), not a water "
                    "shortage sensor. Please clear or replace it in integration options.",
                    self.clean_water_sensor,
                )
                self._warned_clean_attachment = True
            self._clean_sensor_unavailable = False
            self._cached_clean_water_sensor = None
        else:
            clean_water_state = get_entity_state(self.hass, self.clean_water_sensor)
            if clean_water_state is None:
                self._clean_sensor_unavailable = False
                self._cached_clean_water_sensor = None
            elif self._is_state_unavailable(clean_water_state):
                self._clean_sensor_unavailable = True
                self._cached_clean_water_sensor = None
            else:
                self._clean_sensor_unavailable = False
                self._cached_clean_water_sensor = parse_clean_water_sensor(
                    clean_water_state.state
                )

        # Dirty water sensor (supports binary_sensor AND string sensor; guards against *_attached)
        if self.dirty_water_sensor and is_presence_attachment_entity(
            self.dirty_water_sensor
        ):
            if not self._warned_dirty_attachment:
                _LOGGER.warning(
                    "Vacuum Water Level: Ignoring '%s' as dirty_water_sensor because it "
                    "is a tank attachment/presence sensor, not a dirty tank full sensor. "
                    "Please clear or replace it in integration options.",
                    self.dirty_water_sensor,
                )
                self._warned_dirty_attachment = True
            self._dirty_sensor_unavailable = False
            self._cached_dirty_water_sensor = None
        else:
            dirty_water_state = get_entity_state(self.hass, self.dirty_water_sensor)
            if dirty_water_state is None:
                self._dirty_sensor_unavailable = False
                self._cached_dirty_water_sensor = None
            elif self._is_state_unavailable(dirty_water_state):
                self._dirty_sensor_unavailable = True
                self._cached_dirty_water_sensor = None
            else:
                self._dirty_sensor_unavailable = False
                self._cached_dirty_water_sensor = parse_dirty_water_sensor(
                    dirty_water_state.state
                )

    def _is_cleaning(self) -> bool:
        """Determine if the vacuum is currently cleaning using priority detection."""
        return detect_cleaning(
            self._cached_cleaning,
            self._cached_status,
            self._cached_vacuum_state,
        )

    def _is_washing(self) -> bool:
        """Determine if the vacuum is actively washing its mop."""
        return detect_mop_washing(self._cached_status, self._cached_vacuum_state)

    def _record_area_increment(self) -> bool:
        """Record any positive incremental area delta during active cleaning.

        Handles:
            - Stale previous-run area held briefly at session start before resetting to 0
            - Per-run area counters resetting to 0 mid-session (without wraparound jump-back)
            - Cumulative lifetime area counters (monotonic increments)
            - Home Assistant restarts mid-session via persisted session_last_area cursor
            - Single-step glitch protection (> MAX_SINGLE_STEP_AREA_M2)

        Returns:
            True if runtime state was modified.
        """
        if self._cached_area is None:
            return False

        current_area = max(0.0, float(self._cached_area))
        cursor = max(0.0, float(self.state.session_last_area))

        area_delta = 0.0
        changed = False

        if current_area < cursor:
            # Per-run area counter reset to 0 (or jumped down to small new value like 1.5 m²)
            self.state.session_start_area = 0.0
            self.state.session_last_area = current_area
            self.state.session_waiting_for_reset = False
            area_delta = current_area
            changed = True
        elif current_area > cursor:
            area_delta = current_area - cursor
            self.state.session_last_area = current_area
            self.state.session_waiting_for_reset = False
            changed = True

        if area_delta > MAX_SINGLE_STEP_AREA_M2:
            _LOGGER.warning(
                "Vacuum Water Level: Ignoring implausible single-step area jump "
                "(%.1f m² -> %.1f m²); resyncing area cursor.",
                cursor,
                current_area,
            )
            self.state.last_area = current_area
            return True

        if area_delta > 0.0:
            water_used = self.water_model.record_usage(
                area_delta,
                self._cached_mop_mode,
                self._cached_mop_intensity,
                0,
            )
            if water_used > 0.0:
                waste_generated = self.waste_model.record_usage(water_used)
                self.state.water_used_since_refill_ml = round(
                    self.state.water_used_since_refill_ml + water_used, 2
                )
                self.state.clean_water_used_since_waste_empty_ml = round(
                    self.state.clean_water_used_since_waste_empty_ml + water_used, 2
                )
                self.state.waste_collected_ml = round(
                    self.state.waste_collected_ml + waste_generated, 2
                )
            self.state.last_area = current_area
            self.state.last_mop_mode = self._cached_mop_mode
            self.state.last_mop_intensity = self._cached_mop_intensity

            _LOGGER.debug(
                "Vacuum Water Level: Recorded area increment %.2f m² "
                "(water: %.2f mL, total_used: %.1f mL, waste: %.1f mL)",
                area_delta,
                water_used,
                self.state.water_used_since_refill_ml,
                self.state.waste_collected_ml,
            )
            return True

        return changed

    def _record_wash_if_started(self) -> bool:
        """Detect and immediately record mop wash events (pre-, mid-, or post-clean).

        Returns:
            True if runtime state was modified.
        """
        is_washing = self._is_washing()

        if is_washing and not self.state.wash_active:
            self.state.wash_active = True
            wash_ml = self.water_model.record_wash(1)
            waste_ml = self.waste_model.record_usage(wash_ml)
            self.state.water_used_since_refill_ml = round(
                self.state.water_used_since_refill_ml + wash_ml, 2
            )
            self.state.clean_water_used_since_waste_empty_ml = round(
                self.state.clean_water_used_since_waste_empty_ml + wash_ml, 2
            )
            self.state.waste_collected_ml = round(
                self.state.waste_collected_ml + waste_ml, 2
            )
            self.state.wash_count += 1
            _LOGGER.debug(
                "Vacuum Water Level: Mop wash recorded (water: %.1f mL, waste: %.1f mL, "
                "total_used: %.1f mL, total_washes: %d)",
                wash_ml,
                waste_ml,
                self.state.water_used_since_refill_ml,
                self.state.wash_count,
            )
            return True

        if not is_washing and self.state.wash_active:
            self.state.wash_active = False
            return True

        return False

    def _process_cleaning_cycle(self, *, run_checks: bool = True) -> None:
        """Process cleaning/washing state transitions and run refill/warning checks."""
        is_cleaning = self._is_cleaning()
        dirty = False

        # 1. Track mop washes independently of is_cleaning (captures pre/mid/post washes!)
        if self._record_wash_if_started():
            dirty = True

        # 2. Track cleaning session lifecycle & incremental area usage
        if not self.state.cleaning_in_progress and is_cleaning:
            self.state.cleaning_in_progress = True
            self.state.session_checkpointed = False
            start_area = (
                max(0.0, float(self._cached_area))
                if self._cached_area is not None
                else 0.0
            )
            self.state.session_start_area = start_area
            self.state.session_last_area = start_area
            self.state.session_waiting_for_reset = start_area > 0.0
            dirty = True
            _LOGGER.debug(
                "Vacuum Water Level: Cleaning session started for %s (initial area: %.2f m²)",
                self.vacuum_entity_id,
                start_area,
            )

        elif self.state.cleaning_in_progress:
            # Flush any new area delta (both during active cleaning and on final transition out)
            if self._record_area_increment():
                dirty = True

            if not is_cleaning:
                self.state.cleaning_in_progress = False
                self.state.session_waiting_for_reset = False
                self.state.session_checkpointed = False
                dirty = True
                _LOGGER.debug(
                    "Vacuum Water Level: Cleaning session ended for %s "
                    "(total used since refill: %.1f mL, waste: %.1f mL)",
                    self.vacuum_entity_id,
                    self.state.water_used_since_refill_ml,
                    self.state.waste_collected_ml,
                )

        if self.state.last_cleaning_state != is_cleaning:
            self.state.last_cleaning_state = is_cleaning
            dirty = True

        if dirty:
            self._persist()

        if not run_checks:
            return

        # 3. Check for hardware refill/empty clearances first (clears latches and resets tanks)
        self._check_refill()
        self._check_waste_empty()

        # 4. Check for hardware water-low / waste-full warnings -> latch & reserve learning
        self._check_water_low_warning()
        self._check_waste_full_warning()

    def _check_water_low_warning(self) -> None:
        """Latch hardware water-low warnings and learn physical clean reserve.

        Prediction-model alerts drive the binary sensor directly, but NEVER latch
        clean_warning_latched or trigger reserve learning / auto-resets.
        """
        is_low, source = self.get_water_low()

        if is_low and source != "prediction_model":
            if not self.state.clean_warning_latched:
                self.state.clean_warning_latched = True
                total_used = self._get_current_clean_used()

                if total_used >= self.clean_tank_capacity * MIN_USAGE_RATIO_FOR_RESERVE:
                    self.reserve.update_clean_reserve(
                        self.clean_tank_capacity,
                        total_used,
                    )
                    _LOGGER.debug(
                        "Vacuum Water Level: Hardware water low latched. "
                        "Reserve: %.1f mL (source: %s, total_used: %.1f mL)",
                        self.reserve.clean_reserve_ml,
                        source,
                        total_used,
                    )
                else:
                    _LOGGER.debug(
                        "Vacuum Water Level: Hardware water low latched, but reserve "
                        "learning skipped because total_used (%.1f mL) < %.0f%% of capacity (%.1f mL).",
                        total_used,
                        MIN_USAGE_RATIO_FOR_RESERVE * 100.0,
                        self.clean_tank_capacity,
                    )

                self._persist()

    def _check_waste_full_warning(self) -> None:
        """Latch hardware waste-full warnings and learn physical dirty reserve.

        Prediction-model alerts drive the binary sensor directly, but NEVER latch
        dirty_warning_latched or trigger reserve learning / auto-resets.
        """
        is_full, source = self.get_waste_full()

        if is_full and source != "prediction_model":
            if not self.state.dirty_warning_latched:
                self.state.dirty_warning_latched = True
                total_waste = self._get_current_waste_collected()

                if total_waste >= self.dirty_tank_capacity * MIN_USAGE_RATIO_FOR_RESERVE:
                    self.reserve.update_dirty_reserve(
                        self.dirty_tank_capacity,
                        total_waste,
                    )
                    _LOGGER.debug(
                        "Vacuum Water Level: Hardware waste full latched. "
                        "Reserve: %.1f mL (source: %s, total_waste: %.1f mL)",
                        self.reserve.dirty_reserve_ml,
                        source,
                        total_waste,
                    )
                else:
                    _LOGGER.debug(
                        "Vacuum Water Level: Hardware waste full latched, but reserve "
                        "learning skipped because total_waste (%.1f mL) < %.0f%% of capacity (%.1f mL).",
                        total_waste,
                        MIN_USAGE_RATIO_FOR_RESERVE * 100.0,
                        self.dirty_tank_capacity,
                    )

                self._persist()

    def _perform_refill(self, source: str, *, calibrate_against_capacity: bool) -> None:
        """Reset clean water tracking and calibrate if backed by a hardware empty cycle."""
        has_enough_activity = (
            self.water_model.pending_area_m2 >= 5.0
            or self.water_model.pending_wash_count >= 2
        )
        if calibrate_against_capacity and has_enough_activity:
            actual_usage = self.get_effective_clean_capacity()
            self.water_model.calibrate(actual_usage)
            _LOGGER.debug(
                "Vacuum Water Level: Refill detected (source: %s). "
                "Calibrated water model against %.1f mL. Cycles: %d",
                source,
                actual_usage,
                self.water_model.cycles_observed,
            )
        else:
            # Manual top-off or trivial usage: reset accumulators without distorting learned rates
            self.water_model.pending_usage_ml = 0.0
            self.water_model.pending_area_m2 = 0.0
            self.water_model.pending_wash_count = 0
            _LOGGER.debug(
                "Vacuum Water Level: Clean tank reset (source: %s, calibrated=False).",
                source,
            )

        self.state.water_used_since_refill_ml = 0.0
        self.state.last_refill = datetime.now(timezone.utc).isoformat()
        self.state.clean_warning_latched = False
        self._manual_refill_requested = False
        self._persist()

    def _perform_waste_empty(
        self, source: str, *, calibrate_against_capacity: bool
    ) -> None:
        """Reset waste water tracking and calibrate if backed by a hardware full cycle."""
        clean_water_reference = self.state.clean_water_used_since_waste_empty_ml
        if calibrate_against_capacity and clean_water_reference >= 50.0:
            actual_waste = self.get_effective_dirty_capacity()
            self.waste_model.calibrate(actual_waste, clean_water_reference)
            _LOGGER.debug(
                "Vacuum Water Level: Waste empty detected (source: %s). "
                "Calibrated waste model against %.1f mL (clean ref: %.1f mL). Cycles: %d",
                source,
                actual_waste,
                clean_water_reference,
                self.waste_model.cycles_observed,
            )
        else:
            self.waste_model.pending_usage_ml = 0.0
            _LOGGER.debug(
                "Vacuum Water Level: Waste tank reset (source: %s, calibrated=False).",
                source,
            )

        self.state.waste_collected_ml = 0.0
        self.state.clean_water_used_since_waste_empty_ml = 0.0
        self.state.last_waste_empty = datetime.now(timezone.utc).isoformat()
        self.state.dirty_warning_latched = False
        self._manual_empty_requested = False
        self._persist()

    def _check_refill(self) -> None:
        """Check for hardware clean-water refill clearance or manual refill request."""
        dock_error_clean = parse_dock_error_clean(self._cached_dock_error_raw)

        # Guard: if a configured hardware clean indicator is transiently unavailable,
        # never auto-reset based on another sensor's state.
        if (
            not self._manual_refill_requested
            and (self._dock_error_unavailable or self._clean_sensor_unavailable)
        ):
            return

        hardware_cleared = (
            self._previous_clean_water_sensor is True
            and self._cached_clean_water_sensor is False
        ) or (self._previous_dock_error_clean is True and dock_error_clean is False)

        warning_latched = self.state.clean_warning_latched or hardware_cleared

        refill_detected, source = detect_refill(
            self._cached_clean_water_sensor,
            dock_error_clean,
            self._manual_refill_requested,
            warning_was_latched=warning_latched,
        )

        if refill_detected:
            self._perform_refill(
                source,
                calibrate_against_capacity=warning_latched,
            )

    def _check_waste_empty(self) -> None:
        """Check for hardware waste-tank empty clearance or manual empty request."""
        dock_error_dirty = parse_dock_error_dirty(self._cached_dock_error_raw)

        # Guard: if a configured hardware dirty indicator is transiently unavailable,
        # never auto-reset based on another sensor's state.
        if (
            not self._manual_empty_requested
            and (self._dock_error_unavailable or self._dirty_sensor_unavailable)
        ):
            return

        hardware_cleared = (
            self._previous_dirty_water_sensor is True
            and self._cached_dirty_water_sensor is False
        ) or (self._previous_dock_error_dirty is True and dock_error_dirty is False)

        warning_latched = self.state.dirty_warning_latched or hardware_cleared

        empty_detected, source = detect_waste_empty(
            self._cached_dirty_water_sensor,
            dock_error_dirty,
            self._manual_empty_requested,
            warning_was_latched=warning_latched,
        )

        if empty_detected:
            self._perform_waste_empty(
                source,
                calibrate_against_capacity=warning_latched,
            )

    def _persist(self) -> None:
        """Persist all models and state to storage."""
        self.storage.update_water_model(self.water_model)
        self.storage.update_waste_model(self.waste_model)
        self.storage.update_reserve_learning(self.reserve)
        self.storage.update_runtime_state(self.state)
        self.storage.async_delay_save()

    def manual_refill(self) -> None:
        """Handle manual refill button press cleanly (even mid-session)."""
        self._refresh_cached_states()
        self._process_cleaning_cycle(run_checks=False)
        self._perform_refill(
            "manual_refill",
            calibrate_against_capacity=self.state.clean_warning_latched,
        )
        self.async_set_updated_data(self.get_diagnostics())

    def manual_waste_empty(self) -> None:
        """Handle manual waste empty button press cleanly (even mid-session)."""
        self._refresh_cached_states()
        self._process_cleaning_cycle(run_checks=False)
        self._perform_waste_empty(
            "manual_empty",
            calibrate_against_capacity=self.state.dirty_warning_latched,
        )
        self.async_set_updated_data(self.get_diagnostics())

    def clear_prediction_model(self) -> None:
        """Handle clear prediction model button press."""
        self.water_model.reset_model(self.clean_tank_capacity)
        self.waste_model.reset_model(self.dirty_tank_capacity)
        self.reserve.clean_reserve_ml = 0.0
        self.reserve.dirty_reserve_ml = 0.0
        self.reserve.warning_cycles = 0
        self._persist()
        _LOGGER.debug(
            "Vacuum Water Level: Prediction models and learned reserves cleared"
        )
        self.async_set_updated_data(self.get_diagnostics())

    @callback
    def _on_state_change(self, event: Any) -> None:
        """Handle state change events for companion entities."""
        new_state = event.data.get("new_state")
        old_state = event.data.get("old_state")

        if new_state is None:
            return

        entity_id = new_state.entity_id

        _LOGGER.debug(
            "Vacuum Water Level: State change for %s: %s -> %s",
            entity_id,
            old_state.state if old_state else "None",
            new_state.state,
        )

        self._refresh_cached_states()
        self._process_cleaning_cycle()
        self.async_set_updated_data(self.get_diagnostics())

    async def async_setup(self) -> None:
        """Set up the coordinator and subscribe to companion entity state changes."""
        self._refresh_cached_states()

        tracked_entities = [self.vacuum_entity_id]

        for entity_attr in [
            "cleaning_entity",
            "area_entity",
            "status_entity",
            "mop_mode_entity",
            "mop_intensity_entity",
            "dock_error_entity",
            "clean_water_sensor",
            "dirty_water_sensor",
        ]:
            entity_id = getattr(self, entity_attr)
            if entity_id and entity_id not in tracked_entities:
                tracked_entities.append(entity_id)

        unsub = async_track_state_change_event(
            self.hass,
            tracked_entities,
            self._on_state_change,
        )
        self._unsub_trackers.append(unsub)

        _LOGGER.debug(
            "Vacuum Water Level: Tracking %d entities for %s",
            len(tracked_entities),
            self.vacuum_entity_id,
        )

        self._process_cleaning_cycle()
        self.async_set_updated_data(self.get_diagnostics())

    async def async_shutdown(self) -> None:
        """Shut down the coordinator, unsubscribe listeners, and persist final state."""
        for unsub in self._unsub_trackers:
            unsub()
        self._unsub_trackers.clear()

        self._persist()
        await self.storage.async_save()
