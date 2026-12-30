"""Central detection logic for cleaning state, mop washing, water low, and waste full.

This module implements priority-based detection and hardware state parsing.
It is pure Python and unit-testable without Home Assistant.
"""

from __future__ import annotations

from .const import UNAVAILABLE_STATES


def detect_cleaning(
    cleaning_entity_state: bool | None,
    status_entity_value: str | None,
    vacuum_state: str | None,
) -> bool:
    """Detect whether the vacuum is currently cleaning.

    Priority order:
        1. Dedicated cleaning binary sensor
        2. Status sensor (check for active cleaning states)
        3. Vacuum state entity (check for cleaning state)
        4. Fallback (return False)
    """
    # Priority 1: dedicated cleaning binary sensor
    if cleaning_entity_state is not None:
        return cleaning_entity_state

    # Priority 2: status sensor
    if status_entity_value is not None:
        status_lower = str(status_entity_value).lower().strip()
        if status_lower not in UNAVAILABLE_STATES:
            return _is_status_cleaning(status_lower)

    # Priority 3: vacuum state
    if vacuum_state is not None:
        state_lower = str(vacuum_state).lower().strip()
        if state_lower not in UNAVAILABLE_STATES:
            return _is_vacuum_cleaning(state_lower)

    # Priority 4: fallback
    return False


def _is_status_cleaning(status: str) -> bool:
    """Check if a status string indicates active floor cleaning."""
    status_lower = str(status).lower().strip()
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
        "zoned_cleaning",
        "zone_cleaning",
        "room_cleaning",
        "selective_room_cleaning",
        "vacuuming_and_mopping",
        "sweeping_and_mopping",
        "sweeping_and_mopping_up",
    }
    return status_lower in active_cleaning


def _is_vacuum_cleaning(state: str) -> bool:
    """Check if a vacuum entity state indicates active cleaning."""
    state_lower = str(state).lower().strip()
    return state_lower == "cleaning"


def detect_water_low(
    clean_water_sensor_state: bool | None,
    dock_error_state: bool | None,
    predicted_remaining_pct: float,
    threshold_pct: float,
) -> tuple[bool, str]:
    """Detect water low condition (hardware error OR predicted threshold).

    Triggers True if ANY of the following holds:
        1. Clean water sensor reports low/empty (True)
        2. Dock error sensor reports a clean water error (True)
        3. Predicted remaining percentage <= threshold_pct

    Returns:
        Tuple of (is_water_low, source).
    """
    if clean_water_sensor_state is True:
        return (True, "clean_water_sensor")
    if dock_error_state is True:
        return (True, "dock_error_sensor")

    if predicted_remaining_pct <= threshold_pct:
        return (True, "prediction_model")

    if clean_water_sensor_state is False:
        return (False, "clean_water_sensor")
    if dock_error_state is False:
        return (False, "dock_error_sensor")

    return (False, "prediction_model")


def detect_waste_full(
    dirty_water_sensor_state: bool | None,
    dock_error_state: bool | None,
    predicted_waste_pct: float,
    threshold_pct: float,
) -> tuple[bool, str]:
    """Detect waste tank full condition (hardware error OR predicted threshold).

    Triggers True if ANY of the following holds:
        1. Dirty water sensor reports full (True)
        2. Dock error sensor reports a dirty/waste water error (True)
        3. Predicted waste percentage >= threshold_pct

    Returns:
        Tuple of (is_waste_full, source).
    """
    if dirty_water_sensor_state is True:
        return (True, "dirty_water_sensor")
    if dock_error_state is True:
        return (True, "dock_error_sensor")

    if predicted_waste_pct >= threshold_pct:
        return (True, "prediction_model")

    if dirty_water_sensor_state is False:
        return (False, "dirty_water_sensor")
    if dock_error_state is False:
        return (False, "dock_error_sensor")

    return (False, "prediction_model")


def detect_refill(
    clean_water_sensor_state: bool | None,
    dock_error_state: bool | None,
    manual_refill: bool = False,
    warning_was_latched: bool = False,
) -> tuple[bool, str]:
    """Detect whether the clean water tank has been refilled.

    Automatic refill triggers ONLY when:
        - A hardware clean-water warning was previously latched, AND
        - NO configured clean-water hardware indicator is still active (True), AND
        - At least one hardware indicator is explicitly confirmed clear (False).

    This prevents dual-sensor conflicts where one sensor is False while another
    is still reporting an active water-empty error, and prevents false resets
    when sensors briefly become unavailable (None).
    """
    any_hardware_active = (clean_water_sensor_state is True) or (
        dock_error_state is True
    )

    if warning_was_latched and not any_hardware_active:
        if clean_water_sensor_state is False:
            return (True, "clean_water_sensor_cleared")
        if dock_error_state is False:
            return (True, "dock_error_cleared")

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

    Automatic empty triggers ONLY when:
        - A hardware dirty-water warning was previously latched, AND
        - NO configured dirty-water hardware indicator is still active (True), AND
        - At least one hardware indicator is explicitly confirmed clear (False).
    """
    any_hardware_active = (dirty_water_sensor_state is True) or (
        dock_error_state is True
    )

    if warning_was_latched and not any_hardware_active:
        if dirty_water_sensor_state is False:
            return (True, "dirty_water_sensor_cleared")
        if dock_error_state is False:
            return (True, "dock_full_error_cleared")

    if manual_empty:
        return (True, "manual_empty")

    if dirty_water_sensor_state is not None:
        return (False, "dirty_water_sensor")
    if dock_error_state is not None:
        return (False, "dock_error_sensor")

    return (False, "none")


# Exact washing states and exclusions (covers Roborock, Dreame, Ecovacs, Narwal, etc.)
WASHING_EXCLUSION_SUBSTRINGS = (
    "going_to",
    "going to",
    "go_to",
    "go to",
    "returning",
    "dry",
    "done",
    "complete",
    "finished",
    "wait",
    "idle",
    "error",
)

WASHING_EXACT_KEYWORDS = frozenset(
    {
        "washing",
        "mop_washing",
        "washing_mop",
        "washing_mops",
        "washing_the_mop",
        "washing_the_mop_2",
        "dock_washing",
        "cleaning_mop",
        "mop_cleaning",
        "auto_washing",
        "mop_wash",
        "wash_mop",
        "pad_washing",
        "washing_pad",
        "washing_cloth",
        "self_cleaning",
    }
)


def detect_mop_washing(
    status_entity_value: str | None,
    vacuum_state: str | None,
) -> bool:
    """Detect if the vacuum is actively washing its mop right now.

    Recognizes official Roborock states like 'washing_the_mop' and 'washing_the_mop_2'
    while excluding transit/drying states like 'going_to_wash_the_mop' or 'drying'.
    """
    for raw in (status_entity_value, vacuum_state):
        if raw is None:
            continue
        text = str(raw).lower().strip()
        if not text or text in UNAVAILABLE_STATES:
            continue
        if any(excl in text for excl in WASHING_EXCLUSION_SUBSTRINGS):
            continue
        if text in WASHING_EXACT_KEYWORDS:
            return True
        if "wash" in text:
            return True

    return False


# Specific Roborock / dock non-tank errors that must NEVER falsely match clean or dirty tank resets
NON_TANK_DOCK_ERRORS = frozenset(
    {
        "cleaning_tank_full_or_blocked",
        "cleaning tank full or blocked",
        "duct_blockage",
        "duct blockage",
        "no_dustbin",
        "no dustbin",
        "dustbin_full",
        "dust_bin_full",
        "dirty_tank_latch_open",
        "dirty tank latch open",
        "maintenance_brush_jammed",
        "water_filter_blocked",
        "strainer_blocked",
    }
)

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
    "water_shortage",
    "water shortage",
    "clean_water_shortage",
    "clean water shortage",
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
    "waste_water_tank_full",
    "waste water tank full",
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


NORMAL_DOCK_STATES = frozenset(
    {
        "off",
        "false",
        "0",
        "no",
        "ok",
        "normal",
        "none",
        "",
        "idle",
        "docked",
        "charging",
        "ready",
        "standby",
        "cleared",
        "success",
        "no_error",
        "no error",
        "clear",
        "healthy",
        "good",
    }
)


def parse_dock_error_clean(dock_error_raw: str | bool | None) -> bool | None:
    """Parse dock error state for clean water issues.

    Returns:
        True if a clean water empty/low/missing error is detected.
        False if normal / ok / unrelated error.
        None if input is None or transient unavailable/unknown.
    """
    if dock_error_raw is None:
        return None
    if isinstance(dock_error_raw, bool):
        return dock_error_raw
    text = str(dock_error_raw).lower().strip()
    if text in UNAVAILABLE_STATES:
        return None
    if text in NORMAL_DOCK_STATES or text in NON_TANK_DOCK_ERRORS:
        return False

    # Check for specific clean water error keywords
    for keyword in CLEAN_WATER_ERROR_KEYWORDS:
        if keyword in text:
            return True

    # If text explicitly indicates normal / ok / installed / full / ready state
    ok_indicators = (
        "ok",
        "normal",
        "installed",
        "attached",
        "present",
        "inserted",
        "cleared",
        "ready",
        "good",
        "full",
        "healthy",
        "success",
        "clear",
    )
    has_ok = any(ok in text for ok in ok_indicators)
    has_err = any(
        err in text
        for err in (
            "empty",
            "low",
            "shortage",
            "missing",
            "not_installed",
            "not installed",
            "uninstalled",
            "not_attached",
            "not attached",
            "detached",
            "insufficient",
            "dry",
            "problem",
            "fault",
            "leak",
            "blocked",
        )
    )
    if has_ok and not has_err:
        return False

    # Check for general clean water mention with error words (excluding dirty/waste/cleaning_tank)
    has_clean_kw = any(
        kw in text
        for kw in (
            "clean_water",
            "clean water",
            "clean_tank",
            "clean tank",
            "clean_box",
            "clean box",
            "water_box",
            "water box",
            "water_tank",
            "water tank",
            "fresh_water",
            "fresh water",
        )
    )
    if (
        has_clean_kw
        and has_err
        and not any(dirty in text for dirty in ("dirty", "waste", "sewage", "cleaning_tank"))
    ):
        return True

    # Generic dock error indicators (could be clean or dirty)
    if text in ("on", "true", "1", "yes", "error", "problem", "active", "fault"):
        return True

    return False


def parse_dock_error_dirty(dock_error_raw: str | bool | None) -> bool | None:
    """Parse dock error state for dirty/waste water issues.

    Returns:
        True if a dirty/waste water full/overflow/missing error is detected.
        False if normal / ok / unrelated error.
        None if input is None or transient unavailable/unknown.
    """
    if dock_error_raw is None:
        return None
    if isinstance(dock_error_raw, bool):
        return dock_error_raw
    text = str(dock_error_raw).lower().strip()
    if text in UNAVAILABLE_STATES:
        return None
    if text in NORMAL_DOCK_STATES or text in NON_TANK_DOCK_ERRORS:
        return False

    # Check for specific dirty water error keywords
    for keyword in DIRTY_WATER_ERROR_KEYWORDS:
        if keyword in text:
            return True

    # If text explicitly indicates normal / ok / installed / emptied / empty / ready state
    ok_indicators = (
        "ok",
        "normal",
        "installed",
        "attached",
        "present",
        "inserted",
        "cleared",
        "ready",
        "good",
        "empty",
        "emptied",
        "healthy",
        "success",
        "clear",
    )
    has_ok = any(ok in text for ok in ok_indicators)
    has_err = any(
        err in text
        for err in (
            "full",
            "overflow",
            "missing",
            "not_installed",
            "not installed",
            "uninstalled",
            "not_attached",
            "not attached",
            "detached",
            "problem",
            "fault",
            "leak",
            "blocked",
        )
    )
    if has_ok and not has_err:
        return False

    # Check for general dirty/waste mention with error words
    has_dirty_kw = any(kw in text for kw in ("dirty", "waste", "sewage"))
    if (
        has_dirty_kw
        and has_err
        and not any(clean in text for clean in ("clean", "fresh_water", "fresh water"))
    ):
        return True

    # Generic dock error indicators (could be clean or dirty)
    if text in ("on", "true", "1", "yes", "error", "problem", "active", "fault"):
        return True

    return False


def parse_clean_water_sensor(raw: str | bool | None) -> bool | None:
    """Parse a dedicated clean water sensor (binary_sensor OR string sensor).

    Returns:
        True if sensor indicates clean water is low/empty/shortage.
        False if sensor indicates clean water is OK/normal/full.
        None if unavailable/unknown/unparseable.
    """
    if raw is None:
        return None
    if isinstance(raw, bool):
        return raw
    text = str(raw).lower().strip()
    if not text or text in UNAVAILABLE_STATES:
        return None
    if text in ("on", "true", "1", "yes", "active", "problem", "error", "empty", "low", "shortage", "insufficient"):
        return True
    if text in ("off", "false", "0", "no", "inactive", "ok", "normal", "full", "sufficient", "none", "clear"):
        return False
    return parse_dock_error_clean(text)


def parse_dirty_water_sensor(raw: str | bool | None) -> bool | None:
    """Parse a dedicated dirty/waste water sensor (binary_sensor OR string sensor).

    Returns:
        True if sensor indicates dirty/waste tank is full/overflow.
        False if sensor indicates dirty/waste tank is OK/normal/empty.
        None if unavailable/unknown/unparseable.
    """
    if raw is None:
        return None
    if isinstance(raw, bool):
        return raw
    text = str(raw).lower().strip()
    if not text or text in UNAVAILABLE_STATES:
        return None
    if text in ("on", "true", "1", "yes", "active", "problem", "error", "full", "overflow"):
        return True
    if text in ("off", "false", "0", "no", "inactive", "ok", "normal", "empty", "emptied", "none", "clear"):
        return False
    return parse_dock_error_dirty(text)


def is_presence_attachment_entity(entity_id: str | None) -> bool:
    """Return True if an entity ID represents a tank/mop physical attachment sensor.

    Entities like 'binary_sensor.roborock_..._water_box_attached' report 'on'
    during normal operation when the box is attached, NOT when water is empty.
    """
    if not entity_id:
        return False
    lower = entity_id.lower()
    return any(
        token in lower
        for token in (
            "_attached",
            "attached_",
            "_installed",
            "_present",
            "_carriage",
            "mop_attached",
            "water_box_attached",
            "water_tank_attached",
        )
    )
