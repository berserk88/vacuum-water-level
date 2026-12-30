"""Storage layer for Vacuum Water Level integration.

Uses Home Assistant's storage helper for persistence.
All data is stored per config entry, keyed by entry ID.
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant
    from homeassistant.helpers.storage import Store

from .const import (
    DEFAULT_BASE_ML_PER_M2,
    DEFAULT_WASH_VOLUME_ML,
    DEFAULT_WASTE_RATIO,
    MOP_INTENSITY_MULTIPLIERS,
    STORAGE_KEY,
    STORAGE_MINOR_VERSION,
    STORAGE_VERSION,
)
from .learning import (
    ReserveLearning,
    VacuumWaterState,
    WasteModel,
    WaterModel,
)

_LOGGER = logging.getLogger(__name__)

# Current data schema version
DATA_VERSION = 2


class VacuumWaterStorage:
    """Manages persistent storage for a single vacuum config entry."""

    def __init__(self, hass: HomeAssistant, entry_id: str) -> None:
        """Initialize storage for a config entry."""
        self._hass = hass
        self._entry_id = entry_id
        from homeassistant.helpers.storage import Store

        self._store: Store = Store(
            hass,
            STORAGE_VERSION,
            f"{STORAGE_KEY}_{entry_id}",
            minor_version=STORAGE_MINOR_VERSION,
        )
        self._data: dict[str, Any] = {}

    async def async_load(self) -> dict[str, Any]:
        """Load data from storage, applying migrations if needed."""
        raw = await self._store.async_load()
        if raw is None:
            self._data = self._default_data()
        else:
            self._data = self._migrate(raw)

        return self._data

    def _default_data(self) -> dict[str, Any]:
        """Return default data structure for a new vacuum."""
        return {
            "version": DATA_VERSION,
            "water_model": WaterModel().to_dict(),
            "waste_model": WasteModel().to_dict(),
            "reserve_learning": ReserveLearning().to_dict(),
            "runtime_state": VacuumWaterState().to_dict(),
        }

    def _migrate(self, data: dict[str, Any]) -> dict[str, Any]:
        """Migrate data from older schema versions."""
        version = data.get("version", 0)

        if version < 1:
            _LOGGER.info(
                "Vacuum Water Level: Migrating storage from v%d to v1 for entry %s",
                version,
                self._entry_id,
            )
            data.setdefault("water_model", WaterModel().to_dict())
            data.setdefault("waste_model", WasteModel().to_dict())
            data.setdefault("reserve_learning", ReserveLearning().to_dict())
            data.setdefault("runtime_state", VacuumWaterState().to_dict())

            wm = data["water_model"]
            wm.setdefault("correction_factors", {})
            wm["correction_factors"].setdefault("area_ml_per_m2", DEFAULT_BASE_ML_PER_M2)
            wm["correction_factors"].setdefault(
                "mop_intensity_multiplier", dict(MOP_INTENSITY_MULTIPLIERS)
            )
            wm["correction_factors"].setdefault("wash_volume_ml", DEFAULT_WASH_VOLUME_ML)

            wsm = data["waste_model"]
            wsm.setdefault("correction_factors", {})
            wsm["correction_factors"].setdefault("waste_ratio", DEFAULT_WASTE_RATIO)

            rl = data["reserve_learning"]
            rl.setdefault("clean_reserve_ml", 0.0)
            rl.setdefault("dirty_reserve_ml", 0.0)
            rl.setdefault("warning_cycles", 0)

            rs = data["runtime_state"]
            rs.setdefault("water_used_since_refill_ml", 0.0)
            rs.setdefault("waste_collected_ml", 0.0)
            rs.setdefault("clean_water_used_since_waste_empty_ml", 0.0)
            rs.setdefault("last_refill", None)
            rs.setdefault("last_waste_empty", None)
            rs.setdefault("clean_warning_latched", False)
            rs.setdefault("dirty_warning_latched", False)
            rs.setdefault("last_cleaning_state", False)
            rs.setdefault("last_area", 0.0)
            rs.setdefault("last_mop_mode", None)
            rs.setdefault("last_mop_intensity", None)
            rs.setdefault("wash_count", 0)
            rs.setdefault("cleaning_in_progress", False)
            rs.setdefault("session_start_area", 0.0)
            rs.setdefault("session_checkpointed", False)

            version = 1

        if version < 2:
            _LOGGER.info(
                "Vacuum Water Level: Migrating storage from v%d to v%d for entry %s",
                version,
                DATA_VERSION,
                self._entry_id,
            )
            wm = data.setdefault("water_model", WaterModel().to_dict())
            cf = wm.setdefault("correction_factors", {})
            mults = cf.setdefault("mop_intensity_multiplier", {})
            for k, v in MOP_INTENSITY_MULTIPLIERS.items():
                mults.setdefault(k, v)

            rs = data.setdefault("runtime_state", VacuumWaterState().to_dict())
            rs.setdefault("session_last_area", rs.get("last_area", 0.0))
            rs.setdefault("session_waiting_for_reset", False)
            rs.setdefault("wash_active", False)

            data["version"] = DATA_VERSION

        return data

    async def async_save(self) -> None:
        """Save data to storage."""
        await self._store.async_save(self._data)

    def async_delay_save(self, delay: int = 5) -> None:
        """Save data with a delay to batch multiple writes."""
        self._store.async_delay_save(self._save_data, delay)

    def _save_data(self) -> dict[str, Any]:
        """Return data for delayed save."""
        return dict(self._data)

    @property
    def data(self) -> dict[str, Any]:
        """Return current data."""
        return self._data

    def get_water_model(self) -> WaterModel:
        """Get the water model."""
        return WaterModel.from_dict(self._data.get("water_model"))

    def get_waste_model(self) -> WasteModel:
        """Get the waste model."""
        return WasteModel.from_dict(self._data.get("waste_model"))

    def get_reserve_learning(self) -> ReserveLearning:
        """Get reserve learning."""
        return ReserveLearning.from_dict(self._data.get("reserve_learning"))

    def get_runtime_state(self) -> VacuumWaterState:
        """Get runtime state."""
        return VacuumWaterState.from_dict(self._data.get("runtime_state"))

    def update_water_model(self, model: WaterModel) -> None:
        """Update the water model in storage."""
        self._data["water_model"] = model.to_dict()

    def update_waste_model(self, model: WasteModel) -> None:
        """Update the waste model in storage."""
        self._data["waste_model"] = model.to_dict()

    def update_reserve_learning(self, reserve: ReserveLearning) -> None:
        """Update reserve learning in storage."""
        self._data["reserve_learning"] = reserve.to_dict()

    def update_runtime_state(self, state: VacuumWaterState) -> None:
        """Update runtime state in storage."""
        self._data["runtime_state"] = state.to_dict()

    def get_diagnostics(self) -> dict[str, Any]:
        """Return diagnostic data for the diagnostics sensor."""
        water_model = self.get_water_model()
        waste_model = self.get_waste_model()
        reserve = self.get_reserve_learning()

        return {
            "water_model": water_model.to_dict(),
            "waste_model": waste_model.to_dict(),
            "reserve_learning": reserve.to_dict(),
            "storage_version": self._data.get("version", DATA_VERSION),
        }
