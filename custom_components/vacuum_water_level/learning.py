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
    DEFAULT_WASH_VOLUME_ML,
    DEFAULT_WASTE_RATIO,
    DEFAULT_CLEAN_RESERVE_ML,
    DEFAULT_DIRTY_RESERVE_ML,
    EWMA_ALPHA_RESERVE,
    EWMA_ALPHA_CORRECTION,
    EWMA_ALPHA_WASH_VOLUME,
    MOP_INTENSITY_MULTIPLIERS,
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


@dataclass
class WaterModel:
    """Adaptive model for estimating clean water consumption.

    Attributes:
        cycles_observed: Number of refill cycles observed.
        correction_factors: Learned correction factors.
        pending_usage_ml: Accumulated usage since last calibration.
        pending_area_m2: Accumulated area since last calibration.
        pending_wash_count: Wash events since last calibration.
        pending_mop_intensity: Dominant mop intensity since last calibration.
    """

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
        if "wash_volume_ml" not in self.correction_factors:
            self.correction_factors["wash_volume_ml"] = DEFAULT_WASH_VOLUME_ML

    @property
    def learned_wash_volume_ml(self) -> float:
        """Return the learned wash volume."""
        val = self.correction_factors.get("wash_volume_ml", DEFAULT_WASH_VOLUME_ML)
        try:
            wash = float(val)
        except (ValueError, TypeError):
            wash = DEFAULT_WASH_VOLUME_ML
        return max(15.0, min(wash, 150.0))

    @property
    def base_consumption_rate(self) -> float:
        """Return the baseline clean water consumption rate in mL/m²."""
        val = self.correction_factors.get("area_ml_per_m2", DEFAULT_BASE_ML_PER_M2)
        try:
            rate = float(val)
        except (ValueError, TypeError):
            rate = DEFAULT_BASE_ML_PER_M2
        if math.isnan(rate) or rate < 0.5 or rate > 15.0:
            rate = DEFAULT_BASE_ML_PER_M2
            self.correction_factors["area_ml_per_m2"] = rate
        return round(rate, 3)

    def get_effective_consumption_rate(
        self,
        mop_mode: str | None = None,
        mop_intensity: str | None = None,
    ) -> float:
        """Return clean water consumption rate considering mop mode and intensity in mL/m².

        Guarantees that a mopping robot at dock or idle displays its configured/learned
        rate rather than collapsing to 0.0 mL/m². Only returns 0.0 if explicitly set to
        a vacuum-only / mopping-disabled mode.
        """
        vacuum_only_keywords = {
            "vacuum_only", "sweep_only", "no_mop",
            "sweeping", "vacuuming", "dry_vacuum",
        }
        if mop_mode and str(mop_mode).lower().strip() in vacuum_only_keywords:
            return 0.0

        intensity_key = (mop_intensity or "medium").lower().strip()
        # When docked or idle, mop intensity might be reported as off/none/0;
        # in that case, return base consumption rate so the sensor remains informative
        if intensity_key in {"off", "none", "stop", "0", "unknown", "unavailable", ""}:
            intensity_mult = 1.0
        else:
            intensity_mult = self.correction_factors.get("mop_intensity_multiplier", {}).get(
                intensity_key, MOP_INTENSITY_MULTIPLIERS.get(intensity_key, 1.0)
            )
            if intensity_mult <= 0:
                intensity_mult = 1.0

        return round(self.base_consumption_rate * intensity_mult, 3)

    def estimate_usage(
        self,
        area_cleaned_m2: float,
        mop_mode: str | None,
        mop_intensity: str | None,
        wash_count: int,
    ) -> float:
        """Estimate water usage for a cleaning session.

        Args:
            area_cleaned_m2: Area cleaned in square meters.
            mop_mode: Current mop mode (e.g., 'on', 'off', 'none').
            mop_intensity: Mop intensity level.
            wash_count: Number of mop wash events.

        Returns:
            Estimated water usage in mL.
        """
        base_ml_per_m2 = self.correction_factors.get(
            "area_ml_per_m2", DEFAULT_BASE_ML_PER_M2
        )

        # Determine if mopping is active
        # Default to True if no mop mode entity is configured (user likely
        # has a mopping vacuum if they installed this integration)
        # Check BOTH mop_mode and mop_intensity - if either indicates
        # vacuum-only mode, mopping is inactive (OR condition)
        mop_active = True
        vacuum_only_keywords = {
            "off", "none", "stop", "vacuum", "sweep",
            "vacuum_only", "sweep_only", "no_mop",
            "sweeping", "vacuuming",
        }

        if mop_mode is not None:
            mop_lower = str(mop_mode).lower().strip()
            if mop_lower in vacuum_only_keywords:
                mop_active = False

        # Also check mop intensity - if it's "off", vacuum is not mopping
        if mop_intensity is not None and mop_active:
            intensity_lower = str(mop_intensity).lower().strip()
            if intensity_lower in vacuum_only_keywords:
                mop_active = False

        if not mop_active:
            area_usage = 0.0
        else:
            area_usage = area_cleaned_m2 * base_ml_per_m2

        # Intensity multiplier
        intensity_key = (mop_intensity or "medium").lower()
        intensity_mult = self.correction_factors.get(
            "mop_intensity_multiplier", {}
        ).get(intensity_key, MOP_INTENSITY_MULTIPLIERS.get(intensity_key, 1.0))

        # Wash volume
        wash_volume = self.learned_wash_volume_ml

        total = area_usage * intensity_mult + wash_count * wash_volume
        return round(total, 2)

    def record_usage(
        self,
        area_cleaned_m2: float,
        mop_mode: str | None,
        mop_intensity: str | None,
        wash_count: int,
    ) -> float:
        """Record usage and return the estimate for this session.

        Accumulates pending values for future calibration against actual refill.
        """
        estimated = self.estimate_usage(
            area_cleaned_m2, mop_mode, mop_intensity, wash_count
        )
        self.pending_usage_ml += estimated
        self.pending_area_m2 += area_cleaned_m2
        self.pending_wash_count += wash_count
        # Track dominant intensity
        if mop_intensity:
            self.pending_mop_intensity = mop_intensity
        return estimated

    def calibrate(self, actual_usage_ml: float) -> None:
        """Calibrate the model against observed actual usage.

        Called when a refill is detected and we know the total water consumed.
        Updates correction factors using EWMA with strict physical bounds.

        Args:
            actual_usage_ml: Actual water consumed since last refill.
        """
        # Require substantial cleaning and water usage to calibrate.
        # Clearing an error, lifting the tank, or dock checks with trivial usage
        # must NOT trigger calibration.
        if self.pending_area_m2 < 5.0 or actual_usage_ml < 50.0:
            self.pending_usage_ml = 0.0
            self.pending_area_m2 = 0.0
            self.pending_wash_count = 0
            return

        estimated = self.pending_usage_ml
        if estimated <= 0:
            self.pending_usage_ml = 0.0
            self.pending_area_m2 = 0.0
            self.pending_wash_count = 0
            return

        # Bound the ratio to avoid extreme jumps
        ratio = max(0.2, min(actual_usage_ml / estimated, 5.0))

        # Update area consumption rate
        if self.pending_area_m2 >= 5.0:
            current_area_rate = self.base_consumption_rate
            wash_volume = self.learned_wash_volume_ml
            estimated_wash = self.pending_wash_count * wash_volume
            estimated_area = max(0.0, estimated - estimated_wash)
            if estimated_area > 0:
                area_ratio = estimated_area / estimated
                actual_area_usage = actual_usage_ml * area_ratio
                raw_observed_rate = actual_area_usage / self.pending_area_m2
                intensity_key = (self.pending_mop_intensity or "medium").lower().strip()
                intensity_mult = self.correction_factors.get(
                    "mop_intensity_multiplier", {}
                ).get(intensity_key, MOP_INTENSITY_MULTIPLIERS.get(intensity_key, 1.0))
                observed_area_rate = (
                    (raw_observed_rate / intensity_mult)
                    if intensity_mult > 0
                    else raw_observed_rate
                )
                # Strictly bound observed rate between 0.5 and 10.0 mL/m²
                observed_area_rate = max(0.5, min(observed_area_rate, 10.0))
                new_rate = ewma(
                    current_area_rate,
                    observed_area_rate,
                    EWMA_ALPHA_CORRECTION,
                )
                self.correction_factors["area_ml_per_m2"] = round(
                    max(0.5, min(new_rate, 10.0)),
                    4,
                )

        # Update wash volume if we had wash events
        if self.pending_wash_count > 0:
            current_wash = self.learned_wash_volume_ml
            estimated_area_total = self.base_consumption_rate * self.pending_area_m2
            intensity_key = (self.pending_mop_intensity or "medium").lower().strip()
            intensity_mult = self.correction_factors.get(
                "mop_intensity_multiplier", {}
            ).get(intensity_key, 1.0)
            estimated_area_total *= intensity_mult
            if actual_usage_ml > estimated_area_total:
                actual_wash_total = actual_usage_ml - estimated_area_total
                observed_wash = actual_wash_total / self.pending_wash_count
                observed_wash = max(15.0, min(observed_wash, 150.0))
                new_wash = ewma(
                    current_wash,
                    observed_wash,
                    EWMA_ALPHA_WASH_VOLUME,
                )
                self.correction_factors["wash_volume_ml"] = round(
                    max(15.0, min(new_wash, 150.0)),
                    2,
                )

        self.cycles_observed += 1
        # Reset pending
        self.pending_usage_ml = 0.0
        self.pending_area_m2 = 0.0
        self.pending_wash_count = 0

    def reset_model(self) -> None:
        """Reset the adaptive model completely.

        Called by the Clear Prediction Model button.
        Resets water_model and waste_model entirely.
        Does NOT reset reserve learning (clean_reserve_ml, dirty_reserve_ml,
        warning_cycles) - those represent physical vacuum behavior.
        """
        self.cycles_observed = 0
        self.correction_factors = {
            "area_ml_per_m2": DEFAULT_BASE_ML_PER_M2,
            "mop_intensity_multiplier": dict(MOP_INTENSITY_MULTIPLIERS),
            "wash_volume_ml": DEFAULT_WASH_VOLUME_ML,
        }
        self.pending_usage_ml = 0.0
        self.pending_area_m2 = 0.0
        self.pending_wash_count = 0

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
            correction_factors=data.get("correction_factors", {}),
            pending_usage_ml=data.get("pending_usage_ml", 0.0),
            pending_area_m2=data.get("pending_area_m2", 0.0),
            pending_wash_count=data.get("pending_wash_count", 0),
            pending_mop_intensity=data.get("pending_mop_intensity", "medium"),
        )


@dataclass
class WasteModel:
    """Adaptive model for estimating waste water collection.

    Attributes:
        cycles_observed: Number of empty cycles observed.
        correction_factors: Learned correction factors including waste_ratio.
        pending_usage_ml: Accumulated waste estimate since last calibration.
    """

    cycles_observed: int = 0
    correction_factors: dict[str, Any] = field(default_factory=dict)
    pending_usage_ml: float = 0.0

    def __post_init__(self) -> None:
        """Initialize default correction factors."""
        if "waste_ratio" not in self.correction_factors:
            self.correction_factors["waste_ratio"] = DEFAULT_WASTE_RATIO

    @property
    def waste_ratio(self) -> float:
        """Return the learned waste-to-clean ratio."""
        val = self.correction_factors.get("waste_ratio", DEFAULT_WASTE_RATIO)
        try:
            ratio = float(val)
        except (ValueError, TypeError):
            ratio = DEFAULT_WASTE_RATIO
        if math.isnan(ratio) or ratio < 0.2 or ratio > 2.5:
            ratio = DEFAULT_WASTE_RATIO
            self.correction_factors["waste_ratio"] = ratio
        return round(ratio, 4)

    def get_dirty_fill_rate(self, water_consumption_rate_ml_per_m2: float) -> float:
        """Calculate dirty water fill rate in mL/m² from water consumption rate."""
        return round(water_consumption_rate_ml_per_m2 * self.waste_ratio, 3)

    def estimate_waste(self, clean_water_used_ml: float) -> float:
        """Estimate waste water collected based on clean water used."""
        return round(clean_water_used_ml * self.waste_ratio, 2)

    def record_usage(self, clean_water_used_ml: float) -> float:
        """Record waste estimate and accumulate for calibration."""
        estimated = self.estimate_waste(clean_water_used_ml)
        self.pending_usage_ml += estimated
        return estimated

    def calibrate(self, actual_waste_ml: float, clean_water_used_ml: float) -> None:
        """Calibrate the waste model against observed actual waste.

        Called when waste tank is emptied and we know total waste collected.
        Requires substantial usage and bounds ratio to realistic recovery range.

        Args:
            actual_waste_ml: Actual waste water collected since last empty.
            clean_water_used_ml: Clean water used in the same period.
        """
        # Guard against calibration on trivial or zero waste (e.g. error clear)
        if clean_water_used_ml < 50.0 or actual_waste_ml < 20.0:
            self.pending_usage_ml = 0.0
            return

        observed_ratio = actual_waste_ml / clean_water_used_ml
        # Bound the ratio to physical moisture recovery bounds [0.2, 2.5]
        observed_ratio = max(0.2, min(observed_ratio, 2.5))

        current_ratio = self.waste_ratio
        new_ratio = ewma(current_ratio, observed_ratio, EWMA_ALPHA_CORRECTION)
        self.correction_factors["waste_ratio"] = round(
            max(0.2, min(new_ratio, 2.5)),
            4,
        )

        self.cycles_observed += 1
        self.pending_usage_ml = 0.0

    def reset_model(self) -> None:
        """Reset the adaptive model.

        Called by the Clear Prediction Model button.
        """
        self.cycles_observed = 0
        self.correction_factors = {"waste_ratio": DEFAULT_WASTE_RATIO}
        self.pending_usage_ml = 0.0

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
            correction_factors=data.get("correction_factors", {}),
            pending_usage_ml=data.get("pending_usage_ml", 0.0),
        )


@dataclass
class ReserveLearning:
    """Track learned reserve volumes for water low and waste full warnings.

    Most vacuums generate 'water low' before reaching 0%, and 'waste tank full'
    before reaching 100%. This class learns those reserve volumes using EWMA.
    """

    clean_reserve_ml: float = DEFAULT_CLEAN_RESERVE_ML
    dirty_reserve_ml: float = DEFAULT_DIRTY_RESERVE_ML
    warning_cycles: int = 0

    def update_clean_reserve(self, capacity_ml: float, used_ml: float) -> None:
        """Update clean water reserve when a water low warning occurs.

        A reserve represents the small amount of unusable water left in the bottom
        when the low-water sensor trips. It cannot physically exceed 25% of total capacity.
        """
        if capacity_ml <= 0:
            return
        observed_reserve = capacity_ml - used_ml
        # Clamp observed reserve between 0 and 25% of capacity
        max_allowed_reserve = capacity_ml * 0.25
        observed_reserve = max(0.0, min(observed_reserve, max_allowed_reserve))

        self.clean_reserve_ml = round(
            ewma(self.clean_reserve_ml, observed_reserve, EWMA_ALPHA_RESERVE), 2
        )
        self.clean_reserve_ml = max(0.0, min(self.clean_reserve_ml, max_allowed_reserve))
        self.warning_cycles += 1

    def update_dirty_reserve(self, capacity_ml: float, waste_ml: float) -> None:
        """Update dirty water reserve when a waste full warning occurs.

        A dirty reserve represents the safety headspace in the waste tank before overflow.
        It cannot physically exceed 25% of total capacity.
        """
        if capacity_ml <= 0:
            return
        observed_reserve = capacity_ml - waste_ml
        max_allowed_reserve = capacity_ml * 0.25
        observed_reserve = max(0.0, min(observed_reserve, max_allowed_reserve))

        self.dirty_reserve_ml = round(
            ewma(self.dirty_reserve_ml, observed_reserve, EWMA_ALPHA_RESERVE), 2
        )
        self.dirty_reserve_ml = max(0.0, min(self.dirty_reserve_ml, max_allowed_reserve))
        self.warning_cycles += 1

    def effective_clean_capacity(self, capacity_ml: float) -> float:
        """Return effective clean tank capacity after reserve.

        If learned reserve exceeds 25% of capacity (e.g. from historical early warning glitch),
        it is automatically healed and reset to 0.0.
        """
        if capacity_ml <= 0:
            return 0.0
        if self.clean_reserve_ml > capacity_ml * 0.25:
            self.clean_reserve_ml = 0.0
        return max(capacity_ml - self.clean_reserve_ml, 1.0)

    def effective_dirty_capacity(self, capacity_ml: float) -> float:
        """Return effective dirty tank capacity after reserve.

        If learned reserve exceeds 25% of capacity, it is automatically healed and reset to 0.0.
        """
        if capacity_ml <= 0:
            return 0.0
        if self.dirty_reserve_ml > capacity_ml * 0.25:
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
    """Runtime state for a single vacuum's water tracking.

    This holds all mutable runtime data that needs to persist across restarts.
    """

    water_used_since_refill_ml: float = 0.0
    waste_collected_ml: float = 0.0
    clean_water_used_since_waste_empty_ml: float = 0.0
    last_refill: str | None = None
    last_waste_empty: str | None = None
    clean_warning_latched: bool = False
    dirty_warning_latched: bool = False
    last_cleaning_state: bool = False
    last_area: float = 0.0
    last_mop_mode: str | None = None
    last_mop_intensity: str | None = None
    wash_count: int = 0
    cleaning_in_progress: bool = False
    session_start_area: float = 0.0
    session_checkpointed: bool = False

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
            "session_checkpointed": self.session_checkpointed,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any] | None) -> VacuumWaterState:
        """Deserialize from dictionary."""
        if data is None:
            return cls()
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
            last_area=data.get("last_area", 0.0),
            last_mop_mode=data.get("last_mop_mode"),
            last_mop_intensity=data.get("last_mop_intensity"),
            wash_count=data.get("wash_count", 0),
            cleaning_in_progress=data.get("cleaning_in_progress", False),
            session_start_area=data.get("session_start_area", 0.0),
            session_checkpointed=data.get("session_checkpointed", False),
        )


def compute_water_remaining_ml(
    used_ml: float,
    capacity_ml: float,
    reserve_ml: float = 0.0,
) -> float:
    """Compute water remaining volume in mL.

    Guarantees strict physical alignment with clean tank capacity:
    When 0 mL used: remaining = capacity_ml (100% full, e.g. 4,000 mL).
    When used_ml >= capacity_ml: remaining = 0.0 mL.
    """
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
    """Compute water remaining percentage based on total tank capacity.

    Guarantees strict 1:1 mathematical alignment:
    remaining_pct == (remaining_ml / capacity_ml) * 100.0
    under all circumstances (e.g. 4,000 mL at 100%, 2,000 mL at 50%, 0 mL at 0%).
    """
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
    """Compute waste tank fill volume in mL.

    Guarantees strict physical alignment with dirty tank capacity:
    When 0 mL waste: fill = 0.0 mL (0% full).
    When waste_ml >= capacity_ml: fill = capacity_ml (100% full).
    """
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
    """Compute waste tank fill percentage based on total dirty capacity.

    Guarantees strict 1:1 mathematical alignment:
    waste_pct == (waste_ml / capacity_ml) * 100.0
    under all circumstances (e.g. 0 mL at 0%, 2,000 mL at 50%, 4,000 mL at 100%).
    """
    if capacity_ml <= 0:
        return 0.0
    collected_ml = compute_waste_ml(waste_ml, capacity_ml, reserve_ml)
    pct = (collected_ml / capacity_ml) * 100.0
    return max(0.0, min(round(pct, 1), 100.0))
