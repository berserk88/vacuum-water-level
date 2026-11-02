"""Central detection logic for cleaning state, water low, and waste full.

This module implements the priority-based detection described in the spec.
It is pure Python and unit-testable without Home Assistant.
"""

from __future__ import annotations

from typing import Any


def detect_cleaning(
    cleaning_entity_state: bool | None,
    status_entity_value: str | None,
    vacuum_state: str | None,
) -> bool:
    """Detect whether the vacuum is currently cleaning.

    Priority order:
        1. Dedicated cleaning binary sensor
        2. Status sensor (check for cleaning-related states)
        3. Vacuum state entity (check for cleaning states)
        4. Fallback (return False)

    Args:
        cleaning_entity_state: State of the cleaning binary sensor, or None.
        status_entity_value: Value of the status sensor, or None.
        vacuum_state: State string from the vacuum entity, or None.

    Returns:
        True if the vacuum appears to be cleaning.
    """
    # Priority 1: dedicated cleaning binary sensor
    if cleaning_entity_state is not None:
        return cleaning_entity_state

    # Priority 2: status sensor
    if status_entity_value is not None:
        return _is_status_cleaning(status_entity_value)

    # Priority 3: vacuum state
    if vacuum_state is not None:
        return _is_vacuum_cleaning(vacuum_state)

    # Priority 4: fallback
    return False


def _is_status_cleaning(status: str) -> bool:
    """Check if a status string indicates cleaning."""
    status_lower = str(status).lower().strip()
    cleaning_statuses = {
        "cleaning",
        "mopping",
        "sweeping",
        "working",
        "in_cleaning",
        "cleaning_up",
        "segment_cleaning",
        "spot_cleaning",
        "auto_cleaning",
        "quick_build_map",
        "mapping",
        "zoned_cleaning",
        "returning_to_dock",
        "charging",  # Some vacuums report charging while at dock between cleaning segments
    }
    # Only return True for active cleaning states
    active_cleaning = {
        "cleaning",
        "mopping",
        "sweeping",
        "working",
        "in_cleaning",
        "cleaning_up",
        "segment_cleaning",
        "spot_cleaning",
        "auto_cleaning",
        "quick_build_map",
        "mapping",
        "zoned_cleaning",
    }
    return status_lower in active_cleaning


def _is_vacuum_cleaning(state: str) -> bool:
    """Check if a vacuum state indicates cleaning.

    Home Assistant vacuum states:
    - cleaning
    - docked
    - returning
    - error
    - paused
    - idle
    """
    state_lower = str(state).lower().strip()
    return state_lower == "cleaning"


def detect_water_low(
    clean_water_sensor_state: bool | None,
    dock_error_state: bool | None,
    predicted_remaining_pct: float,
    threshold_pct: float,
) -> tuple[bool, str]:
    """Detect water low condition.

    Priority order:
        1. Clean water box binary sensor (True = low)
        2. Dock error sensor (True = clean water error)
        3. Prediction model (based on estimated remaining)

    Args:
        clean_water_sensor_state: State of clean water box sensor (True = water low/empty).
            None if not configured.
        dock_error_state: State of dock error sensor (True = error).
            None if not configured.
        predicted_remaining_pct: Predicted water remaining percentage.
        threshold_pct: Threshold percentage for water low warning.

    Returns:
        Tuple of (is_water_low, source) where source is the detection method used.
    """
    # Priority 1 & 2: If ANY configured hardware sensor indicates water low, report it
    if clean_water_sensor_state is True:
        return (True, "clean_water_sensor")
    if dock_error_state is True:
        return (True, "dock_error_sensor")

    # If physical sensors are configured and neither is True, physical sensors say water is OK
    if clean_water_sensor_state is not None:
        return (False, "clean_water_sensor")
    if dock_error_state is not None:
        return (False, "dock_error_sensor")

    # Priority 3: prediction model (only when no hardware sensors are configured)
    is_low = predicted_remaining_pct <= threshold_pct
    return (is_low, "prediction_model")


def detect_waste_full(
    dirty_water_sensor_state: bool | None,
    dock_error_state: bool | None,
    predicted_waste_pct: float,
    threshold_pct: float,
) -> tuple[bool, str]:
    """Detect waste tank full condition.

    Priority order:
        1. Dirty water box binary sensor (True = full)
        2. Dock error sensor (True = dirty water error)
        3. Prediction model

    Args:
        dirty_water_sensor_state: State of dirty water box sensor (True = tank full).
            None if not configured.
        dock_error_state: State of dock error sensor (True = error).
            None if not configured.
        predicted_waste_pct: Predicted waste tank fill percentage.
        threshold_pct: Threshold percentage for waste full warning.

    Returns:
        Tuple of (is_waste_full, source) where source is the detection method used.
    """
    # Priority 1 & 2: If ANY configured hardware sensor indicates full, report it
    if dirty_water_sensor_state is True:
        return (True, "dirty_water_sensor")
    if dock_error_state is True:
        return (True, "dock_error_sensor")

    # If physical sensors are configured and neither is True, physical sensors say waste is OK
    if dirty_water_sensor_state is not None:
        return (False, "dirty_water_sensor")
    if dock_error_state is not None:
        return (False, "dock_error_sensor")

    # Priority 3: prediction model
    is_full = predicted_waste_pct >= threshold_pct
    return (is_full, "prediction_model")


def detect_refill(
    clean_water_sensor_state: bool | None,
    dock_error_state: bool | None,
    manual_refill: bool = False,
    warning_was_latched: bool = False,
) -> tuple[bool, str]:
    """Detect whether the clean water tank has been refilled.

    Priority order:
        1. Clean water binary sensor clears (was warning, now clear)
        2. Dock error clears (was error, now clear)
        3. Manual refill button

    A refill is detected if:
    - Clean water sensor cleared after warning
    - Dock error cleared after warning
    - Manual refill button was pressed

    Args:
        clean_water_sensor_state: Current state of clean water sensor (True = low).
            None if not configured.
        dock_error_state: Current dock error state.
            None if not configured.
        manual_refill: Whether the manual refill button was pressed.
        warning_was_latched: Whether a water low warning was previously latched.

    Returns:
        Tuple of (refill_detected, source).
    """
    # Priority 1: clean water sensor clears after a warning
    if clean_water_sensor_state is not None:
        if warning_was_latched and not clean_water_sensor_state:
            return (True, "clean_water_sensor_cleared")

    # Priority 2: dock error clears after a warning
    if dock_error_state is not None:
        if warning_was_latched and not dock_error_state:
            return (True, "dock_error_cleared")

    # Priority 3: manual refill button
    if manual_refill:
        return (True, "manual_refill")

    if clean_water_sensor_state is not None:
        return (False, "clean_water_sensor")
    if dock_error_state is not None:
        return (False, "dock_error_sensor")

    return (False, "none")


def detect_waste_empty(
    dirty_water_sensor_state: bool | None,
    dock_error_state: bool | None,
    manual_empty: bool = False,
    warning_was_latched: bool = False,
) -> tuple[bool, str]:
    """Detect whether the waste tank has been emptied.

    Priority order:
        1. Dirty water binary sensor clears (was full, now clear)
        2. Dock full error clears (was error, now clear)
        3. Manual empty button

    Args:
        dirty_water_sensor_state: Current state of dirty water sensor (True = full).
            None if not configured.
        dock_error_state: Current dock error state.
            None if not configured.
        manual_empty: Whether the manual empty button was pressed.
        warning_was_latched: Whether a waste full warning was previously latched.

    Returns:
        Tuple of (empty_detected, source).
    """
    # Priority 1: dirty water sensor clears after a warning
    if dirty_water_sensor_state is not None:
        if warning_was_latched and not dirty_water_sensor_state:
            return (True, "dirty_water_sensor_cleared")

    # Priority 2: dock full error clears after a warning
    if dock_error_state is not None:
        if warning_was_latched and not dock_error_state:
            return (True, "dock_full_error_cleared")

    # Priority 3: manual empty button
    if manual_empty:
        return (True, "manual_empty")

    if dirty_water_sensor_state is not None:
        return (False, "dirty_water_sensor")
    if dock_error_state is not None:
        return (False, "dock_error_sensor")

    return (False, "none")


def detect_mop_washing(
    status_entity_value: str | None,
    vacuum_state: str | None,
) -> bool:
    """Detect if the vacuum is currently washing its mop.

    Checks status sensor and vacuum state for washing-related keywords.

    Args:
        status_entity_value: Value of the status sensor, or None.
        vacuum_state: State string from the vacuum entity, or None.

    Returns:
        True if mop washing is detected.
    """
    washing_keywords = {
        "washing",
        "mop_washing",
        "washing_mop",
        "dock_washing",
        "cleaning_mop",
        "mop_cleaning",
        "auto_washing",
        "washing_mops",
    }

    if status_entity_value is not None:
        status_lower = str(status_entity_value).lower().strip()
        if status_lower in washing_keywords:
            return True
        # Also check if "wash" is in the status
        if "wash" in status_lower and "mop" not in status_lower:
            return True

    if vacuum_state is not None:
        state_lower = str(vacuum_state).lower().strip()
        if state_lower in washing_keywords:
            return True

    return False


# Dock error parsing keywords
CLEAN_WATER_ERROR_KEYWORDS = [
    "clean_water_empty",
    "clean water empty",
    "clean_tank_empty",
    "clean tank empty",
    "clean_box_empty",
    "clean box empty",
    "clean_water_box_empty",
    "clean water box empty",
    "clean_water_tank_empty",
    "clean water tank empty",
    "empty_water_tank",
    "empty water tank",
    "empty_clean_tank",
    "empty clean tank",
    "empty_water_box",
    "empty water box",
    "empty_clean_water_tank",
    "empty clean water tank",
    "water_box_empty",
    "water box empty",
    "water_tank_empty",
    "water tank empty",
    "water_empty",
    "water empty",
    "no_water",
    "no water",
    "water_low",
    "water low",
    "low_water",
    "low water",
    "clean_water_low",
    "clean water low",
    "clean_tank_low",
    "clean tank low",
    "water_box_low",
    "water box low",
    "water_tank_low",
    "water tank low",
    "water_insufficient",
    "water insufficient",
    "insufficient_water",
    "insufficient water",
    "clean_water_insufficient",
    "clean water insufficient",
    "water_box_missing",
    "water box missing",
    "water_tank_missing",
    "water tank missing",
    "clean_tank_missing",
    "clean tank missing",
    "clean_water_missing",
    "clean water missing",
    "clean_water_box_missing",
    "clean water box missing",
    "water_box_not_installed",
    "water box not installed",
    "water_tank_not_installed",
    "water tank not installed",
    "clean_water_not_installed",
    "clean water not installed",
    "clean_water_box_not_installed",
    "clean water box not installed",
    "clean_tank_not_installed",
    "clean tank not installed",
    "water_box_uninstalled",
    "water box uninstalled",
    "clean_water_box_filter_blocked",
    "clean water filter blocked",
]

DIRTY_WATER_ERROR_KEYWORDS = [
    "dirty_water_full",
    "dirty water full",
    "dirty_tank_full",
    "dirty tank full",
    "dirty_box_full",
    "dirty box full",
    "dirty_water_box_full",
    "dirty water box full",
    "dirty_water_tank_full",
    "dirty water tank full",
    "waste_water_full",
    "waste water full",
    "waste_tank_full",
    "waste tank full",
    "waste_box_full",
    "waste box full",
    "waste_full",
    "waste full",
    "dirty_full",
    "dirty full",
    "tank_full",
    "tank full",
    "sewage_tank_full",
    "sewage tank full",
    "sewage_full",
    "sewage full",
    "dirty_water_overflow",
    "dirty water overflow",
    "waste_overflow",
    "waste overflow",
    "waste_tank_overflow",
    "waste tank overflow",
    "dirty_tank_overflow",
    "dirty tank overflow",
    "dirty_box_missing",
    "dirty box missing",
    "dirty_tank_missing",
    "dirty tank missing",
    "waste_tank_missing",
    "waste tank missing",
    "dirty_water_missing",
    "dirty water missing",
    "dirty_water_box_missing",
    "dirty water box missing",
    "dirty_box_not_installed",
    "dirty box not installed",
    "dirty_tank_not_installed",
    "dirty tank not installed",
    "waste_tank_not_installed",
    "waste tank not installed",
    "dirty_water_not_installed",
    "dirty water not installed",
    "dirty_water_box_not_installed",
    "dirty water box not installed",
    "dirty_box_uninstalled",
    "dirty box uninstalled",
    "dirty_tank_uninstalled",
    "dirty tank uninstalled",
    "waste_tank_uninstalled",
    "waste tank uninstalled",
]


NORMAL_DOCK_STATES = (
    "off", "false", "0", "no", "ok", "normal", "none", "",
    "idle", "docked", "charging", "ready", "standby", "cleared", "success",
    "no_error", "no error", "clear", "healthy", "good",
)


def parse_dock_error_clean(dock_error_raw: str | bool | None) -> bool | None:
    """Parse dock error state for clean water issues.

    Checks if the dock error text indicates a clean water problem
    (empty, low, missing, not installed). Returns True if clean water issue detected,
    False if normal / cleared / ok or unrelated, None if no input.
    """
    if dock_error_raw is None:
        return None
    if isinstance(dock_error_raw, bool):
        return dock_error_raw
    text = str(dock_error_raw).lower().strip()
    if text in NORMAL_DOCK_STATES:
        return False

    # Check for specific clean water error keywords
    for keyword in CLEAN_WATER_ERROR_KEYWORDS:
        if keyword in text:
            return True

    # If text explicitly indicates normal / ok / installed / full / ready state
    ok_indicators = (
        "ok", "normal", "installed", "attached", "present", "inserted",
        "cleared", "ready", "good", "full", "healthy", "success", "clear"
    )
    has_ok = any(ok in text for ok in ok_indicators)
    has_err = any(err in text for err in (
        "empty", "low", "missing", "not_installed", "not installed",
        "uninstalled", "not_attached", "not attached", "detached",
        "insufficient", "dry", "problem", "fault", "leak", "blocked"
    ))
    if has_ok and not has_err:
        return False

    # Check for general clean water mention with error words
    has_clean_kw = any(kw in text for kw in ("clean", "water_box", "water box", "water_tank", "water tank", "fresh_water", "fresh water"))
    if has_clean_kw and has_err and not any(dirty in text for dirty in ("dirty", "waste", "sewage")):
        return True

    # Generic dock error indicators (could be clean or dirty)
    if text in ("on", "true", "1", "yes", "error", "problem", "active", "fault"):
        return True

    return False


def parse_dock_error_dirty(dock_error_raw: str | bool | None) -> bool | None:
    """Parse dock error state for dirty/waste water issues.

    Checks if the dock error text indicates a dirty/waste water problem
    (tank full, overflow, missing). Returns True if dirty water issue detected,
    False if normal / cleared / ok or unrelated, None if no input.
    """
    if dock_error_raw is None:
        return None
    if isinstance(dock_error_raw, bool):
        return dock_error_raw
    text = str(dock_error_raw).lower().strip()
    if text in NORMAL_DOCK_STATES:
        return False

    # Check for specific dirty water error keywords
    for keyword in DIRTY_WATER_ERROR_KEYWORDS:
        if keyword in text:
            return True

    # If text explicitly indicates normal / ok / installed / emptied / empty / ready state
    ok_indicators = (
        "ok", "normal", "installed", "attached", "present", "inserted",
        "cleared", "ready", "good", "empty", "emptied", "healthy", "success", "clear"
    )
    has_ok = any(ok in text for ok in ok_indicators)
    has_err = any(err in text for err in (
        "full", "overflow", "missing", "not_installed", "not installed",
        "uninstalled", "not_attached", "not attached", "detached",
        "problem", "fault", "leak", "blocked"
    ))
    if has_ok and not has_err:
        return False

    # Check for general dirty/waste mention with error words
    has_dirty_kw = any(kw in text for kw in ("dirty", "waste", "sewage"))
    if has_dirty_kw and has_err and not any(clean in text for clean in ("clean", "fresh_water", "fresh water")):
        return True

    # Generic dock error indicators (could be clean or dirty)
    if text in ("on", "true", "1", "yes", "error", "problem", "active", "fault"):
        return True

    return False
