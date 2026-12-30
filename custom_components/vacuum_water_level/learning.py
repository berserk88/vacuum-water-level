"""Adaptive learning engine for water consumption and waste water estimation.

This module is pure Python with no Home Assistant dependencies, making it
easy to unit-test independently of the HA framework.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Any

from .const import (
    DEFAULT_BASE_ML_PER_M2,
    DEFAULT_CLEAN_RESERVE_ML,
    DEFAULT_DIRTY_RESERVE_ML,
    DEFAULT_DOCK_BASE_ML_PER_M2,
    DEFAULT_DOCK_WASH_VOLUME_ML,
    DEFAULT_DOCK_WASTE_RATIO,
    DEFAULT_WASH_VOLUME_ML,
    DEFAULT_WASTE_RATIO,
    DOCK_TANK_CAPACITY_THRESHOLD_ML,
    EWMA_ALPHA_CORRECTION,
    EWMA_ALPHA_RESERVE,
    EWMA_ALPHA_WASH_VOLUME,
    MAX_AREA_RATE_ML_PER_M2,
    MAX_RESERVE_CAPACITY_RATIO,
    MAX_WASH_VOLUME_ML,
    MAX_WASTE_RATIO,
    MIN_AREA_RATE_ML_PER_M2,
    MIN_WASH_VOLUME_ML,
    MIN_WASTE_RATIO,
    MOP_INTENSITY_MULTIPLIERS,
    UNAVAILABLE_STATES,
)

VACUUM_ONLY_KEYWORDS = frozenset(
    {
        "off",
        "none",
        "stop",
        "vacuum",
        "sweep",
        "vacuum_only",
        "sweep_only",
        "no_mop",
        "sweeping",
        "vacuuming",
        "dry_vacuum",
    }
)


def ewma(current: float, observation: float, alpha: float) -> float:
    """Exponentially weighted moving average update.

    Args:
        current: The current EWMA value.
        observation: The new observation.
        alpha: Smoothing factor in [0, 1]. Higher alpha weights new data more.

    Returns:
        Updated EWMA value.
    """
    if current is None or math.isnan(current):
        return observation
    return current * (1.0 - alpha) + observation * alpha


def is_mopping_active(mop_mode: str | None, mop_intensity: str | None) -> bool:
    """Return True if mopping is active based on mop mode and intensity.

    Defaults to True when companion entities are unconfigured/unavailable.
    Returns False if either mop_mode or mop_intensity explicitly indicates
    vacuum-only / off mode.
    """
    if mop_mode is not None:
        mop_lower = str(mop_mode).lower().strip()
        if mop_lower and mop_lower not in UNAVAILABLE_STATES:
            if mop_lower in VACUUM_ONLY_KEYWORDS:
                return False

    if mop_intensity is not None:
        intensity_lower = str(mop_intensity).lower().strip()
        if intensity_lower and intensity_lower not in UNAVAILABLE_STATES:
            if intensity_lower in VACUUM_ONLY_KEYWORDS:
                return False

    return True


@dataclass
class WaterModel:
    """Adaptive model for estimating clean water consumption."""

    cycles_observed: int = 0
    correction_factors: dict[str, Any] = field(default_factory=dict)
    pending_usage_ml: float = 0.0
    pending_area_m2: float = 0.0
    pending_wash_count: int = 0
    pending_mop_intensity: str = "medium"

    def __post_init__(self) -> None:
        """Initialize default correction factors."""
        if "area_ml_per_m2" not in self.correction_factors:
            self.correction_factors["area_ml_per_m2"] = DEFAULT_BASE_ML_PER_M2
        if "mop_intensity_multiplier" not in self.correction_factors:
            self.correction_factors["mop_intensity_multiplier"] = dict(
                MOP_INTENSITY_MULTIPLIERS
            )
        else:
            # Ensure newer intensity keys (e.g. Roborock smart_mode/deep) exist
            for k, v in MOP_INTENSITY_MULTIPLIERS.items():
                self.correction_factors["mop_intensity_multiplier"].setdefault(k, v)
        if "wash_volume_ml" not in self.correction_factors:
            self.correction_factors["wash_volume_ml"] = DEFAULT_WASH_VOLUME_ML

    def apply_tank_scale_defaults(self, tank_capacity_ml: float) -> None:
        """Adjust uncalibrated defaults for large auto-wash dock tanks (>= 1000 mL).

        Only applies when cycles_observed == 0 and factors are still at the
        small-onboard baseline, so learned models are never overwritten.
        """
        if self.cycles_observed > 0 or tank_capacity_ml < DOCK_TANK_CAPACITY_THRESHOLD_ML:
            return
        if self.correction_factors.get("area_ml_per_m2") == DEFAULT_BASE_ML_PER_M2:
            self.correction_factors["area_ml_per_m2"] = DEFAULT_DOCK_BASE_ML_PER_M2
        if self.correction_factors.get("wash_volume_ml") == DEFAULT_WASH_VOLUME_ML:
            self.correction_factors["wash_volume_ml"] = DEFAULT_DOCK_WASH_VOLUME_ML

    @property
    def learned_wash_volume_ml(self) -> float:
        """Return the learned wash volume bounded to physical limits."""
        val = self.correction_factors.get("wash_volume_ml", DEFAULT_WASH_VOLUME_ML)
        try:
            wash = float(val)
        except (ValueError, TypeError):
            wash = DEFAULT_WASH_VOLUME_ML
        if math.isnan(wash) or wash < MIN_WASH_VOLUME_ML or wash > MAX_WASH_VOLUME_ML:
            wash = DEFAULT_WASH_VOLUME_ML
            self.correction_factors["wash_volume_ml"] = wash
        return round(wash, 2)

    @property
    def base_consumption_rate(self) -> float:
        """Return the baseline clean water consumption rate in mL/m²."""
        val = self.correction_factors.get("area_ml_per_m2", DEFAULT_BASE_ML_PER_M2)
        try:
            rate = float(val)
        except (ValueError, TypeError):
            rate = DEFAULT_BASE_ML_PER_M2
        if math.isnan(rate) or rate < MIN_AREA_RATE_ML_PER_M2 or rate > MAX_AREA_RATE_ML_PER_M2:
            rate = DEFAULT_BASE_ML_PER_M2
            self.correction_factors["area_ml_per_m2"] = rate
        return round(rate, 3)

    def _get_intensity_multiplier(self, mop_intensity: str | None) -> float:
        """Resolve mop intensity multiplier safely."""
        intensity_key = (mop_intensity or "medium").lower().strip()
        if intensity_key in {"off", "none", "stop", "0", "unknown", "unavailable", ""}:
            return 1.0
        mult = self.correction_factors.get("mop_intensity_multiplier", {}).get(
            intensity_key, MOP_INTENSITY_MULTIPLIERS.get(intensity_key, 1.0)
        )
        try:
            mult_f = float(mult)
        except (ValueError, TypeError):
            return 1.0
        return mult_f if mult_f > 0 else 1.0

    def get_effective_consumption_rate(
        self,
        mop_mode: str | None = None,
        mop_intensity: str | None = None,
    ) -> float:
        """Return clean water consumption rate considering mop mode and intensity in mL/m².

        Docked or idle mopping robots preserve their configured/learned rate rather
        than collapsing to 0.0 mL/m². Only returns 0.0 if explicitly set to a
        vacuum-only mode.
        """
        explicit_vacuum_only = {
            "vacuum_only",
            "sweep_only",
            "no_mop",
            "sweeping",
            "vacuuming",
            "dry_vacuum",
        }
        if mop_mode and str(mop_mode).lower().strip() in explicit_vacuum_only:
            return 0.0

        intensity_mult = self._get_intensity_multiplier(mop_intensity)
        return round(self.base_consumption_rate * intensity_mult, 3)

    def estimate_usage(
        self,
        area_cleaned_m2: float,
        mop_mode: str | None,
        mop_intensity: str | None,
        wash_count: int,
    ) -> float:
        """Estimate water usage for a cleaning increment or session in mL."""
        safe_area = max(0.0, float(area_cleaned_m2 or 0.0))
        safe_washes = max(0, int(wash_count or 0))

        mop_active = is_mopping_active(mop_mode, mop_intensity)
        if not mop_active or safe_area <= 0.0:
            area_usage = 0.0
        else:
            intensity_mult = self._get_intensity_multiplier(mop_intensity)
            area_usage = safe_area * self.base_consumption_rate * intensity_mult

        wash_usage = safe_washes * self.learned_wash_volume_ml
        return round(area_usage + wash_usage, 2)

    def record_usage(
        self,
        area_cleaned_m2: float,
        mop_mode: str | None,
        mop_intensity: str | None,
        wash_count: int,
    ) -> float:
        """Record area and/or wash usage and return estimated mL consumed.

        Only accumulates pending_area_m2 when mopping is actually active, so
        dry vacuum-only runs never dilute future clean-water rate calibration.
        """
        safe_area = max(0.0, float(area_cleaned_m2 or 0.0))
        safe_washes = max(0, int(wash_count or 0))
        mop_active = is_mopping_active(mop_mode, mop_intensity)

        estimated = self.estimate_usage(safe_area, mop_mode, mop_intensity, safe_washes)
        self.pending_usage_ml += estimated
        if mop_active and safe_area > 0.0:
            self.pending_area_m2 += safe_area
            if mop_intensity and str(mop_intensity).lower().strip() not in (
                VACUUM_ONLY_KEYWORDS | UNAVAILABLE_STATES
            ):
                self.pending_mop_intensity = str(mop_intensity).lower().strip()
        if safe_washes > 0:
            self.pending_wash_count += safe_washes
        return estimated

    def record_wash(self, wash_count: int = 1) -> float:
        """Record one or more standalone mop wash events immediately."""
        safe_washes = max(0, int(wash_count or 0))
        if safe_washes <= 0:
            return 0.0
        wash_ml = round(safe_washes * self.learned_wash_volume_ml, 2)
        self.pending_usage_ml += wash_ml
        self.pending_wash_count += safe_washes
        return wash_ml

    def calibrate(self, actual_usage_ml: float) -> None:
        """Calibrate the model against observed actual water usage.

        Called when a hardware-backed refill is detected and we know the true
        effective volume consumed. Uses adaptive early EWMA weights so the model
        converges rapidly within the first 1-3 refill cycles while staying within
        strict physical bounds.
        """
        has_enough_activity = (
            self.pending_area_m2 >= 5.0 or self.pending_wash_count >= 2
        )
        if not has_enough_activity or actual_usage_ml < 50.0:
            self.pending_usage_ml = 0.0
            self.pending_area_m2 = 0.0
            self.pending_wash_count = 0
            return

        estimated = self.pending_usage_ml
        if estimated <= 0.0:
            self.pending_usage_ml = 0.0
            self.pending_area_m2 = 0.0
            self.pending_wash_count = 0
            return

        # Adaptive early learning rate: converges quickly on first cycles, stabilizes later
        area_alpha = max(EWMA_ALPHA_CORRECTION, 1.0 / (self.cycles_observed + 2))
        wash_alpha = max(EWMA_ALPHA_WASH_VOLUME, 1.0 / (self.cycles_observed + 3))

        # Proportional attribution between floor mopping and mop washing
        wash_volume = self.learned_wash_volume_ml
        estimated_wash = self.pending_wash_count * wash_volume
        estimated_area = max(0.0, estimated - estimated_wash)

        # Update area consumption rate
        if self.pending_area_m2 >= 5.0 and estimated_area > 0.0:
            current_area_rate = self.base_consumption_rate
            area_share = estimated_area / estimated
            actual_area_usage = actual_usage_ml * area_share
            raw_observed_rate = actual_area_usage / self.pending_area_m2
            intensity_mult = self._get_intensity_multiplier(self.pending_mop_intensity)
            observed_area_rate = (
                raw_observed_rate / intensity_mult
                if intensity_mult > 0
                else raw_observed_rate
            )
            observed_area_rate = max(
                MIN_AREA_RATE_ML_PER_M2,
                min(observed_area_rate, MAX_AREA_RATE_ML_PER_M2),
            )
            new_rate = ewma(current_area_rate, observed_area_rate, area_alpha)
            self.correction_factors["area_ml_per_m2"] = round(
                max(MIN_AREA_RATE_ML_PER_M2, min(new_rate, MAX_AREA_RATE_ML_PER_M2)),
                4,
            )

        # Update wash volume if we had wash events
        if self.pending_wash_count > 0:
            current_wash = self.learned_wash_volume_ml
            if estimated_area > 0.0:
                intensity_mult = self._get_intensity_multiplier(
                    self.pending_mop_intensity
                )
                estimated_area_total = (
                    self.base_consumption_rate * self.pending_area_m2 * intensity_mult
                )
                if actual_usage_ml > estimated_area_total:
                    actual_wash_total = actual_usage_ml - estimated_area_total
                else:
                    wash_share = estimated_wash / estimated
                    actual_wash_total = actual_usage_ml * wash_share
            else:
                actual_wash_total = actual_usage_ml

            observed_wash = actual_wash_total / self.pending_wash_count
            observed_wash = max(
                MIN_WASH_VOLUME_ML, min(observed_wash, MAX_WASH_VOLUME_ML)
            )
            new_wash = ewma(current_wash, observed_wash, wash_alpha)
            self.correction_factors["wash_volume_ml"] = round(
                max(MIN_WASH_VOLUME_ML, min(new_wash, MAX_WASH_VOLUME_ML)),
                2,
            )

        self.cycles_observed += 1
        self.pending_usage_ml = 0.0
        self.pending_area_m2 = 0.0
        self.pending_wash_count = 0

    def reset_model(self, tank_capacity_ml: float | None = None) -> None:
        """Reset the adaptive model to defaults (dock-scaled if capacity >= 1000 mL)."""
        self.cycles_observed = 0
        self.correction_factors = {
            "area_ml_per_m2": DEFAULT_BASE_ML_PER_M2,
            "mop_intensity_multiplier": dict(MOP_INTENSITY_MULTIPLIERS),
            "wash_volume_ml": DEFAULT_WASH_VOLUME_ML,
        }
        self.pending_usage_ml = 0.0
        self.pending_area_m2 = 0.0
        self.pending_wash_count = 0
        if tank_capacity_ml is not None:
            self.apply_tank_scale_defaults(tank_capacity_ml)

    def to_dict(self) -> dict[str, Any]:
        """Serialize to dictionary for storage."""
        return {
            "cycles_observed": self.cycles_observed,
            "correction_factors": self.correction_factors,
            "pending_usage_ml": self.pending_usage_ml,
            "pending_area_m2": self.pending_area_m2,
            "pending_wash_count": self.pending_wash_count,
            "pending_mop_intensity": self.pending_mop_intensity,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any] | None) -> WaterModel:
        """Deserialize from dictionary."""
        if data is None:
            return cls()
        return cls(
            cycles_observed=data.get("cycles_observed", 0),
            correction_factors=dict(data.get("correction_factors", {})),
            pending_usage_ml=data.get("pending_usage_ml", 0.0),
            pending_area_m2=data.get("pending_area_m2", 0.0),
            pending_wash_count=data.get("pending_wash_count", 0),
            pending_mop_intensity=data.get("pending_mop_intensity", "medium"),
        )


@dataclass
class WasteModel:
    """Adaptive model for estimating waste water collection."""

    cycles_observed: int = 0
    correction_factors: dict[str, Any] = field(default_factory=dict)
    pending_usage_ml: float = 0.0

    def __post_init__(self) -> None:
        """Initialize default correction factors."""
        if "waste_ratio" not in self.correction_factors:
            self.correction_factors["waste_ratio"] = DEFAULT_WASTE_RATIO

    def apply_tank_scale_defaults(self, dirty_tank_capacity_ml: float) -> None:
        """Adjust uncalibrated waste ratio default for auto-wash dock tanks."""
        if (
            self.cycles_observed > 0
            or dirty_tank_capacity_ml < DOCK_TANK_CAPACITY_THRESHOLD_ML
        ):
            return
        if self.correction_factors.get("waste_ratio") == DEFAULT_WASTE_RATIO:
            self.correction_factors["waste_ratio"] = DEFAULT_DOCK_WASTE_RATIO

    @property
    def waste_ratio(self) -> float:
        """Return the learned waste-to-clean ratio."""
        val = self.correction_factors.get("waste_ratio", DEFAULT_WASTE_RATIO)
        try:
            ratio = float(val)
        except (ValueError, TypeError):
            ratio = DEFAULT_WASTE_RATIO
        if math.isnan(ratio) or ratio < MIN_WASTE_RATIO or ratio > MAX_WASTE_RATIO:
            ratio = DEFAULT_WASTE_RATIO
            self.correction_factors["waste_ratio"] = ratio
        return round(ratio, 4)

    def get_dirty_fill_rate(self, water_consumption_rate_ml_per_m2: float) -> float:
        """Calculate dirty water fill rate in mL/m² from water consumption rate."""
        return round(water_consumption_rate_ml_per_m2 * self.waste_ratio, 3)

    def estimate_waste(self, clean_water_used_ml: float) -> float:
        """Estimate waste water collected based on clean water used."""
        return round(max(0.0, float(clean_water_used_ml or 0.0)) * self.waste_ratio, 2)

    def record_usage(self, clean_water_used_ml: float) -> float:
        """Record waste estimate and accumulate for calibration."""
        estimated = self.estimate_waste(clean_water_used_ml)
        self.pending_usage_ml += estimated
        return estimated

    def calibrate(self, actual_waste_ml: float, clean_water_used_ml: float) -> None:
        """Calibrate the waste model against observed actual waste."""
        if clean_water_used_ml < 50.0 or actual_waste_ml < 20.0:
            self.pending_usage_ml = 0.0
            return

        observed_ratio = actual_waste_ml / clean_water_used_ml
        observed_ratio = max(MIN_WASTE_RATIO, min(observed_ratio, MAX_WASTE_RATIO))

        alpha = max(EWMA_ALPHA_CORRECTION, 1.0 / (self.cycles_observed + 2))
        current_ratio = self.waste_ratio
        new_ratio = ewma(current_ratio, observed_ratio, alpha)
        self.correction_factors["waste_ratio"] = round(
            max(MIN_WASTE_RATIO, min(new_ratio, MAX_WASTE_RATIO)),
            4,
        )

        self.cycles_observed += 1
        self.pending_usage_ml = 0.0

    def reset_model(self, dirty_tank_capacity_ml: float | None = None) -> None:
        """Reset the adaptive model."""
        self.cycles_observed = 0
        self.correction_factors = {"waste_ratio": DEFAULT_WASTE_RATIO}
        self.pending_usage_ml = 0.0
        if dirty_tank_capacity_ml is not None:
            self.apply_tank_scale_defaults(dirty_tank_capacity_ml)

    def to_dict(self) -> dict[str, Any]:
        """Serialize to dictionary for storage."""
        return {
            "cycles_observed": self.cycles_observed,
            "correction_factors": self.correction_factors,
            "pending_usage_ml": self.pending_usage_ml,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any] | None) -> WasteModel:
        """Deserialize from dictionary."""
        if data is None:
            return cls()
        return cls(
            cycles_observed=data.get("cycles_observed", 0),
            correction_factors=dict(data.get("correction_factors", {})),
            pending_usage_ml=data.get("pending_usage_ml", 0.0),
        )


@dataclass
class ReserveLearning:
    """Track learned reserve volumes for hardware water low and waste full warnings."""

    clean_reserve_ml: float = DEFAULT_CLEAN_RESERVE_ML
    dirty_reserve_ml: float = DEFAULT_DIRTY_RESERVE_ML
    warning_cycles: int = 0

    def update_clean_reserve(self, capacity_ml: float, used_ml: float) -> None:
        """Update clean water reserve when a hardware water low warning occurs."""
        if capacity_ml <= 0:
            return
        observed_reserve = capacity_ml - used_ml
        max_allowed_reserve = capacity_ml * MAX_RESERVE_CAPACITY_RATIO
        observed_reserve = max(0.0, min(observed_reserve, max_allowed_reserve))

        self.clean_reserve_ml = round(
            ewma(self.clean_reserve_ml, observed_reserve, EWMA_ALPHA_RESERVE), 2
        )
        self.clean_reserve_ml = max(
            0.0, min(self.clean_reserve_ml, max_allowed_reserve)
        )
        self.warning_cycles += 1

    def update_dirty_reserve(self, capacity_ml: float, waste_ml: float) -> None:
        """Update dirty water reserve when a hardware waste full warning occurs."""
        if capacity_ml <= 0:
            return
        observed_reserve = capacity_ml - waste_ml
        max_allowed_reserve = capacity_ml * MAX_RESERVE_CAPACITY_RATIO
        observed_reserve = max(0.0, min(observed_reserve, max_allowed_reserve))

        self.dirty_reserve_ml = round(
            ewma(self.dirty_reserve_ml, observed_reserve, EWMA_ALPHA_RESERVE), 2
        )
        self.dirty_reserve_ml = max(
            0.0, min(self.dirty_reserve_ml, max_allowed_reserve)
        )
        self.warning_cycles += 1

    def effective_clean_capacity(self, capacity_ml: float) -> float:
        """Return effective clean tank capacity after reserve (with self-healing)."""
        if capacity_ml <= 0:
            return 0.0
        if self.clean_reserve_ml > capacity_ml * MAX_RESERVE_CAPACITY_RATIO:
            self.clean_reserve_ml = 0.0
        return max(capacity_ml - self.clean_reserve_ml, 1.0)

    def effective_dirty_capacity(self, capacity_ml: float) -> float:
        """Return effective dirty tank capacity after reserve (with self-healing)."""
        if capacity_ml <= 0:
            return 0.0
        if self.dirty_reserve_ml > capacity_ml * MAX_RESERVE_CAPACITY_RATIO:
            self.dirty_reserve_ml = 0.0
        return max(capacity_ml - self.dirty_reserve_ml, 1.0)

    def to_dict(self) -> dict[str, Any]:
        """Serialize to dictionary for storage."""
        return {
            "clean_reserve_ml": self.clean_reserve_ml,
            "dirty_reserve_ml": self.dirty_reserve_ml,
            "warning_cycles": self.warning_cycles,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any] | None) -> ReserveLearning:
        """Deserialize from dictionary."""
        if data is None:
            return cls()
        return cls(
            clean_reserve_ml=data.get("clean_reserve_ml", DEFAULT_CLEAN_RESERVE_ML),
            dirty_reserve_ml=data.get("dirty_reserve_ml", DEFAULT_DIRTY_RESERVE_ML),
            warning_cycles=data.get("warning_cycles", 0),
        )


@dataclass
class VacuumWaterState:
    """Runtime state for a single vacuum's water tracking (persisted across restarts)."""

    water_used_since_refill_ml: float = 0.0
    waste_collected_ml: float = 0.0
    clean_water_used_since_waste_empty_ml: float = 0.0
    last_refill: str | None = None
    last_waste_empty: str | None = None
    clean_warning_latched: bool = False  # Hardware clean-water warning latch ONLY
    dirty_warning_latched: bool = False  # Hardware dirty-water warning latch ONLY
    last_cleaning_state: bool = False
    last_area: float = 0.0
    last_mop_mode: str | None = None
    last_mop_intensity: str | None = None
    wash_count: int = 0
    cleaning_in_progress: bool = False
    session_start_area: float = 0.0
    session_last_area: float = 0.0
    session_waiting_for_reset: bool = False
    session_checkpointed: bool = False
    wash_active: bool = False

    def to_dict(self) -> dict[str, Any]:
        """Serialize to dictionary for storage."""
        return {
            "water_used_since_refill_ml": self.water_used_since_refill_ml,
            "waste_collected_ml": self.waste_collected_ml,
            "clean_water_used_since_waste_empty_ml": self.clean_water_used_since_waste_empty_ml,
            "last_refill": self.last_refill,
            "last_waste_empty": self.last_waste_empty,
            "clean_warning_latched": self.clean_warning_latched,
            "dirty_warning_latched": self.dirty_warning_latched,
            "last_cleaning_state": self.last_cleaning_state,
            "last_area": self.last_area,
            "last_mop_mode": self.last_mop_mode,
            "last_mop_intensity": self.last_mop_intensity,
            "wash_count": self.wash_count,
            "cleaning_in_progress": self.cleaning_in_progress,
            "session_start_area": self.session_start_area,
            "session_last_area": self.session_last_area,
            "session_waiting_for_reset": self.session_waiting_for_reset,
            "session_checkpointed": self.session_checkpointed,
            "wash_active": self.wash_active,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any] | None) -> VacuumWaterState:
        """Deserialize from dictionary."""
        if data is None:
            return cls()
        last_area = data.get("last_area", 0.0)
        return cls(
            water_used_since_refill_ml=data.get("water_used_since_refill_ml", 0.0),
            waste_collected_ml=data.get("waste_collected_ml", 0.0),
            clean_water_used_since_waste_empty_ml=data.get(
                "clean_water_used_since_waste_empty_ml", 0.0
            ),
            last_refill=data.get("last_refill"),
            last_waste_empty=data.get("last_waste_empty"),
            clean_warning_latched=data.get("clean_warning_latched", False),
            dirty_warning_latched=data.get("dirty_warning_latched", False),
            last_cleaning_state=data.get("last_cleaning_state", False),
            last_area=last_area,
            last_mop_mode=data.get("last_mop_mode"),
            last_mop_intensity=data.get("last_mop_intensity"),
            wash_count=data.get("wash_count", 0),
            cleaning_in_progress=data.get("cleaning_in_progress", False),
            session_start_area=data.get("session_start_area", 0.0),
            session_last_area=data.get("session_last_area", last_area),
            session_waiting_for_reset=data.get("session_waiting_for_reset", False),
            session_checkpointed=data.get("session_checkpointed", False),
            wash_active=data.get("wash_active", False),
        )


def compute_water_remaining_ml(
    used_ml: float,
    capacity_ml: float,
    reserve_ml: float = 0.0,
) -> float:
    """Compute water remaining volume in mL (strictly aligned with tank capacity)."""
    if capacity_ml <= 0:
        return 0.0
    safe_used = max(0.0, used_ml)
    remaining_ml = max(0.0, capacity_ml - safe_used)
    return round(min(remaining_ml, capacity_ml), 1)


def compute_water_remaining_pct(
    used_ml: float,
    capacity_ml: float,
    reserve_ml: float = 0.0,
) -> float:
    """Compute water remaining percentage: strictly (remaining_ml / capacity_ml) * 100."""
    if capacity_ml <= 0:
        return 0.0
    remaining_ml = compute_water_remaining_ml(used_ml, capacity_ml, reserve_ml)
    pct = (remaining_ml / capacity_ml) * 100.0
    return max(0.0, min(round(pct, 1), 100.0))


def compute_waste_ml(
    waste_ml: float,
    capacity_ml: float,
    reserve_ml: float = 0.0,
) -> float:
    """Compute waste tank fill volume in mL (strictly aligned with dirty capacity)."""
    if capacity_ml <= 0:
        return 0.0
    safe_waste = max(0.0, waste_ml)
    collected_ml = min(safe_waste, capacity_ml)
    return round(collected_ml, 1)


def compute_waste_pct(
    waste_ml: float,
    capacity_ml: float,
    reserve_ml: float = 0.0,
) -> float:
    """Compute waste tank fill percentage: strictly (waste_ml / capacity_ml) * 100."""
    if capacity_ml <= 0:
        return 0.0
    collected_ml = compute_waste_ml(waste_ml, capacity_ml, reserve_ml)
    pct = (collected_ml / capacity_ml) * 100.0
    return max(0.0, min(round(pct, 1), 100.0))
