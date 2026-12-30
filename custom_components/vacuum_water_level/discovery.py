"""Companion entity auto-discovery and state helpers for vacuum water tracking.

This module discovers companion entities for a given vacuum entity using
heuristic scoring. It is vendor-neutral and does not hardcode any
vendor-specific entity IDs. It scores candidates by:
    - Same device (via entity registry device_id and slug matching)
    - Entity domain (binary_sensor, select, sensor)
    - Entity name/ID substring matching with false-positive exclusions
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import TYPE_CHECKING

from .const import SQ_FT_TO_SQ_M, UNAVAILABLE_STATES
from .detection import is_presence_attachment_entity

if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant, State

_LOGGER = logging.getLogger(__name__)


@dataclass
class EntityCandidate:
    """A discovered companion entity candidate."""

    entity_id: str
    confidence: float  # 0.0 to 1.0
    reason: str


# Generic substring patterns for entity discovery
CLEANING_PATTERNS = ["is_cleaning", "cleaning_state", "cleaning"]
AREA_PATTERNS = ["cleaning_area", "cleaned_area", "area_cleaned", "clean_area", "cleanedarea", "area"]
STATUS_PATTERNS = ["status", "state", "activity", "work_mode"]
MOP_MODE_PATTERNS = ["mop_mode", "mopmode", "mopping_mode"]
MOP_INTENSITY_PATTERNS = [
    "mop_intensity",
    "mopintensity",
    "water_volume",
    "water_flow",
    "mop_water",
]
DOCK_ERROR_PATTERNS = ["dock_error", "dock_status", "error", "fault", "warning"]
CLEAN_WATER_PATTERNS = [
    "water_shortage",
    "clean_water_empty",
    "clean_water_low",
    "clean_water_status",
    "clean_water_tank",
    "clean_water_box",
    "clean_water",
    "cleanwater",
    "water_box",
    "waterbox",
    "water_level",
]
DIRTY_WATER_PATTERNS = [
    "dirty_water_full",
    "dirty_water_status",
    "dirty_water_tank",
    "dirty_water_box",
    "dirty_water",
    "dirtywater",
    "waste_water_tank",
    "waste_water",
    "wastewater",
    "dirty_box",
    "waste_tank",
    "dirty_tank",
]

# Exclusion substrings that indicate a non-matching entity for a given companion role
CLEANING_EXCLUSIONS = (
    "cleaning_area",
    "cleaned_area",
    "cleaning_time",
    "cleaning_duration",
    "cleaning_progress",
    "cleaning_count",
    "total_cleaning",
    "last_clean",
    "cleaning_tank",
    "cleaning_brush",
    "self_cleaning",
)

WATER_SENSOR_EXCLUSIONS = (
    "water_remaining",
    "water_used",
    "water_consumption",
    "water_low_threshold",
    "dirty_water_fill_rate",
    "waste_tank_level",
    "waste_tank_volume",
    "waste_tank_full",
    "mop_drying",
    "drying",
    "latch",
)

CUMULATIVE_AREA_HINTS = (
    "total_cleaning_area",
    "total_cleaned_area",
    "total_area",
    "lifetime",
)


def _get_vacuum_slug(entity_id: str) -> str:
    """Extract the slug stem from a vacuum entity ID.

    Example: 'vacuum.roborock_qrevo_maxv' -> 'roborock_qrevo_maxv'
    """
    if "." in entity_id:
        return entity_id.split(".", 1)[1]
    return entity_id


def _is_excluded(comp_type: str, entity_id: str, entity_name: str | None) -> bool:
    """Return True if an entity should be excluded from a companion type."""
    entity_lower = entity_id.lower()
    name_lower = (entity_name or "").lower()

    if comp_type == "cleaning":
        if any(excl in entity_lower for excl in CLEANING_EXCLUSIONS):
            return True
        if any(
            token in name_lower
            for token in ("area", "time", "duration", "progress", "count", "total")
        ):
            return True

    if comp_type in ("clean_water", "dirty_water"):
        if is_presence_attachment_entity(entity_id):
            return True
        if any(excl in entity_lower for excl in WATER_SENSOR_EXCLUSIONS):
            return True

    if comp_type == "clean_water":
        if any(tok in entity_lower for tok in ("dirty", "waste", "sewage")):
            return True

    if comp_type == "dirty_water":
        if any(tok in entity_lower for tok in ("clean_water", "fresh_water")):
            return True

    if comp_type == "dock_error":
        # Avoid selecting vacuum's own generic error when looking for dock error if possible
        # (handled via score bonus for 'dock' below, not hard exclusion)
        pass

    return False


def _score_entity(
    entity_id: str,
    entity_name: str | None,
    patterns: list[str],
    vacuum_slug: str,
    comp_type: str | None = None,
    same_device_id: bool = False,
) -> tuple[float, str]:
    """Score an entity candidate by how well it matches.

    Args:
        entity_id: The candidate entity ID.
        entity_name: The friendly name of the entity, or None.
        patterns: Substring patterns to match against.
        vacuum_slug: The vacuum's slug stem for same-device scoring.
        comp_type: Optional companion type for role-specific ranking adjustments.
        same_device_id: True if the entity shares the exact HA device_id.

    Returns:
        Tuple of (score, reason).
    """
    if comp_type and _is_excluded(comp_type, entity_id, entity_name):
        return (0.0, "")

    score = 0.0
    reasons: list[str] = []

    candidate_slug = _get_vacuum_slug(entity_id)
    is_same_device = same_device_id or bool(vacuum_slug and vacuum_slug in candidate_slug)
    if is_same_device:
        score += 0.3
        reasons.append("same_device")

    entity_lower = entity_id.lower()
    domain = entity_lower.split(".", 1)[0] if "." in entity_lower else ""

    pattern_matched = False
    for pattern in patterns:
        if pattern in entity_lower:
            score += 0.4
            reasons.append(f"pattern_match:{pattern}")
            pattern_matched = True
            break

    if entity_name:
        name_lower = entity_name.lower()
        for pattern in patterns:
            if pattern in name_lower or pattern.replace("_", " ") in name_lower:
                score += 0.3
                reasons.append(f"name_match:{pattern}")
                pattern_matched = True
                break

    # If the entity only matched on device slug without ANY pattern match, it's not a candidate
    if not pattern_matched:
        return (0.0, "")

    # Role-specific tie-breakers
    if comp_type == "cleaning" and domain == "binary_sensor":
        score += 0.08
        reasons.append("binary_sensor_preferred")

    if comp_type == "area":
        if any(hint in entity_lower for hint in CUMULATIVE_AREA_HINTS):
            score -= 0.15
            reasons.append("cumulative_penalty")
        elif "cleaning_area" in entity_lower or "cleaned_area" in entity_lower:
            score += 0.08
            reasons.append("session_area_preferred")

    if comp_type == "dock_error" and "dock" in entity_lower:
        score += 0.1
        reasons.append("dock_preferred")

    if comp_type == "clean_water" and (
        "shortage" in entity_lower or "empty" in entity_lower or "low" in entity_lower
    ):
        score += 0.1
        reasons.append("shortage_preferred")

    if score >= 0.7:
        score = min(score + 0.05, 1.0)

    score = max(0.0, min(round(score, 4), 1.0))
    reason = ",".join(reasons) if reasons else ""
    return (score, reason)


def discover_companion_entities(
    hass: HomeAssistant,
    vacuum_entity_id: str,
) -> dict[str, EntityCandidate | None]:
    """Discover companion entities for a vacuum.

    Returns:
        Dictionary mapping companion type to the best EntityCandidate, or None.
        Keys: cleaning, area, status, mop_mode, mop_intensity, dock_error,
              clean_water, dirty_water
    """
    vacuum_slug = _get_vacuum_slug(vacuum_entity_id)

    try:
        from homeassistant.helpers import entity_registry as er

        ent_reg = er.async_get(hass)
    except Exception as err:
        _LOGGER.warning("Vacuum Water Level: Could not access entity registry: %s", err)
        ent_reg = None

    vacuum_device_id: str | None = None
    if ent_reg is not None:
        vac_entry = None
        if hasattr(ent_reg, "async_get"):
            try:
                vac_entry = ent_reg.async_get(vacuum_entity_id)
            except Exception:
                vac_entry = None
        if vac_entry is not None and getattr(vac_entry, "device_id", None):
            vacuum_device_id = vac_entry.device_id

    candidates_by_type: dict[str, list[EntityCandidate]] = {
        "cleaning": [],
        "area": [],
        "status": [],
        "mop_mode": [],
        "mop_intensity": [],
        "dock_error": [],
        "clean_water": [],
        "dirty_water": [],
    }

    pattern_map = {
        "cleaning": CLEANING_PATTERNS,
        "area": AREA_PATTERNS,
        "status": STATUS_PATTERNS,
        "mop_mode": MOP_MODE_PATTERNS,
        "mop_intensity": MOP_INTENSITY_PATTERNS,
        "dock_error": DOCK_ERROR_PATTERNS,
        "clean_water": CLEAN_WATER_PATTERNS,
        "dirty_water": DIRTY_WATER_PATTERNS,
    }

    domain_map = {
        "cleaning": {"binary_sensor", "sensor"},
        "area": {"sensor"},
        "status": {"sensor"},
        "mop_mode": {"select", "sensor"},
        "mop_intensity": {"select", "sensor"},
        "dock_error": {"binary_sensor", "sensor"},
        "clean_water": {"binary_sensor", "sensor"},
        "dirty_water": {"binary_sensor", "sensor"},
    }

    # Iterate through entity registry
    if ent_reg is not None:
        for entity_entry in ent_reg.entities.values():
            entity_id = entity_entry.entity_id
            if entity_id == vacuum_entity_id:
                continue
            domain = entity_id.split(".")[0] if "." in entity_id else ""
            entry_device_id = getattr(entity_entry, "device_id", None)
            same_dev = bool(
                vacuum_device_id
                and isinstance(entry_device_id, str)
                and entry_device_id == vacuum_device_id
            )

            for comp_type, patterns in pattern_map.items():
                if domain not in domain_map[comp_type]:
                    continue

                score, reason = _score_entity(
                    entity_id,
                    entity_entry.name or entity_entry.original_name,
                    patterns,
                    vacuum_slug,
                    comp_type=comp_type,
                    same_device_id=same_dev,
                )

                if score > 0:
                    candidates_by_type[comp_type].append(
                        EntityCandidate(
                            entity_id=entity_id,
                            confidence=score,
                            reason=reason,
                        )
                    )

    # Also check states for entities not in registry
    all_states = hass.states.async_all()
    for state in all_states:
        entity_id = state.entity_id
        if entity_id == vacuum_entity_id:
            continue
        domain = entity_id.split(".")[0] if "." in entity_id else ""
        friendly_name = state.name

        for comp_type, patterns in pattern_map.items():
            if domain not in domain_map[comp_type]:
                continue

            if any(c.entity_id == entity_id for c in candidates_by_type[comp_type]):
                continue

            score, reason = _score_entity(
                entity_id,
                friendly_name,
                patterns,
                vacuum_slug,
                comp_type=comp_type,
            )

            if score > 0:
                candidates_by_type[comp_type].append(
                    EntityCandidate(
                        entity_id=entity_id,
                        confidence=score,
                        reason=reason,
                    )
                )

    # Select best candidate for each type
    result: dict[str, EntityCandidate | None] = {}
    for comp_type, candidates in candidates_by_type.items():
        if candidates:
            best = max(candidates, key=lambda c: c.confidence)
            if best.confidence >= 0.3:
                result[comp_type] = best
            else:
                result[comp_type] = None
        else:
            result[comp_type] = None

    return result


def get_entity_state(hass: HomeAssistant, entity_id: str | None) -> State | None:
    """Get the state of an entity, or None if not configured."""
    if entity_id is None:
        return None
    return hass.states.get(entity_id)


def get_bool_state(state: State | None) -> bool | None:
    """Get a boolean value from an entity state, ignoring unavailable/unknown."""
    if state is None or state.state is None:
        return None
    value = str(state.state).lower().strip()
    if value in UNAVAILABLE_STATES:
        return None
    if value in ("on", "true", "1", "yes", "open", "active", "error", "problem"):
        return True
    if value in ("off", "false", "0", "no", "closed", "inactive", "ok", "normal"):
        return False
    return None


def get_float_state(state: State | None) -> float | None:
    """Get a float value from an entity state, returning None if unavailable/unparseable."""
    if state is None or state.state is None:
        return None
    raw_str = str(state.state).strip()
    if raw_str.lower() in UNAVAILABLE_STATES:
        return None
    try:
        return float(raw_str)
    except (ValueError, TypeError):
        attrs = getattr(state, "attributes", None) or {}
        for attr_key in ("value", "measurement", "area", "cleaned_area"):
            if attr_key in attrs:
                try:
                    return float(attrs[attr_key])
                except (ValueError, TypeError):
                    continue
        return None


def get_area_m2_state(state: State | None) -> float | None:
    """Get an area measurement converted to square meters (m²).

    Automatically converts imperial square feet (ft² / sq ft / ft2) to m²
    based on the entity's unit_of_measurement attribute.
    """
    val = get_float_state(state)
    if val is None:
        return None
    if val < 0:
        return 0.0
    attrs = getattr(state, "attributes", None) or {}
    unit = str(attrs.get("unit_of_measurement", "")).lower().strip()
    if unit in ("ft²", "ft2", "sq ft", "sq. ft.", "sqft", "square feet", "ft^2"):
        return round(val * SQ_FT_TO_SQ_M, 4)
    return val


def get_str_state(state: State | None) -> str | None:
    """Get a string value from an entity state, returning None for unknown/unavailable."""
    if state is None or state.state is None:
        return None
    val = str(state.state).strip()
    if val.lower() in UNAVAILABLE_STATES:
        return None
    return val
