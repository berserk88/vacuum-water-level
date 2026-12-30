# Changelog

## [1.3.0] - 2026-12-30

### Fixed
- **Incremental Real-Time Area Tracking (No Wraparound or Restart Spikes)**: Replaced end-of-session and `session_checkpointed` accounting with a persisted incremental area cursor (`session_last_area`). Fixes stale previous-run area wraparound (where crossing the previous run's area caused usage to jump backwards), keeps `Water Used Since Refill` 100% live and synchronized with `Water Remaining` during active cleaning, allows seamless continued tracking after mid-clean refills, and prevents lifetime-area spikes on Home Assistant restarts.
- **Roborock Mop Wash Detection & Immediate Accounting**: Fixed `detect_mop_washing` rejecting Roborock's official `"washing_the_mop"` / `"washing_the_mop_2"` status strings while excluding `"going_to_wash_the_mop"` and drying states. Pre-clean, mid-clean, and post-clean mop washes are now recorded immediately into clean/waste totals instead of being dropped when `is_cleaning` is `False`.
- **Dual-Sensor False-Reset Loop Eliminated**: Fixed `detect_refill` and `detect_waste_empty` where a healthy (`False`) tank sensor immediately reset the tank to 100% while `dock_error` was still actively reporting `water_empty` or `waste_water_tank_full`. Auto-reset now requires a latched hardware warning AND all configured hardware indicators to be confirmed clear (`False`).
- **Unavailable / Unknown State Resilience**: Transient `unavailable` or `unknown` entity states (e.g. Wi-Fi or Roborock cloud blips) are now treated as `None` (no-op) rather than `"ok"`/`False` or `0.0 m²`, preventing unexpected tank resets and area glitches.
- **Roborock Dock Error & Attachment Sensor Safeguards**: Prevents `cleaning_tank_full_or_blocked`, `duct_blockage`, `no_dustbin`, and `dirty_tank_latch_open` from falsely triggering clean-water empty errors or resetting tanks. Auto-discovery now excludes `*_attached`/`*_installed` presence sensors (such as `water_box_attached`), prefers `water_shortage` and per-run `cleaning_area` over `total_cleaning_area`, and the coordinator safely ignores misconfigured attachment sensors with a helpful log warning.
- **Hybrid Hardware + Prediction Threshold Alerts**: `Water Low` and `Waste Tank Full` binary sensors now trigger whenever EITHER a hardware sensor/dock error is active OR the predicted percentage crosses the configured threshold—while keeping hardware warning latches strictly separate so predicted thresholds never cause false auto-resets.
- **Dock-Scale Calibration & Faster Convergence**: Expanded physical learning bounds (`area_ml_per_m2` up to `30.0`, `wash_volume_ml` up to `400.0`, `waste_ratio` in `[0.15, 1.5]`), added dock-appropriate initial defaults for large tanks (`>= 1,000 mL`), added adaptive early EWMA convergence, excluded dry vacuum-only area from mopping calibration, and restricted model calibration to ground-truth hardware-empty/full cycles (preventing manual half-tank top-offs from distorting learned rates).
- **Area Unit Conversion & Sensor Semantics**: Automatically converts `ft²` area sensors to `m²`, removes the misleading `battery` device class from percentage water/waste sensors, populates initial coordinator data immediately on setup, and updates device `sw_version` dynamically.

## [1.2.4] - 2026-11-01

### Fixed
- **100% Mathematical Alignment for Volume (mL) and Fill (%)**: Completely harmonized clean water and waste water volume and percentage calculations. For any tank capacity $C$, remaining percentage is guaranteed to strictly equal $(V_{\text{remaining}} / C) \times 100\%$ and waste percentage strictly equals $(V_{\text{waste}} / C) \times 100\%$. At 100% full, a 4,000 mL clean tank always displays 4,000 mL (100.0%); at 50%, it always displays 2,000 mL (50.0%); at 0 mL waste, a waste tank always displays 0 mL (0.0%).
- **Rate Sensor Preservation Across Refill and Error Clears**: Fixed issue where `sensor.<vacuum>_water_consumption_rate` and `sensor.<vacuum>_dirty_water_fill_rate` collapsed to `0.0 mL/m²` after refilling the tank or clearing dock error states. Docked or idle vacuums now preserve and display their configured/learned mopping rates, only returning 0.0 if explicitly set to vacuum-only mode.
- **Trivial-Usage Calibration Protection**: Added guards ensuring `WaterModel.calibrate()` and `WasteModel.calibrate()` only trigger after meaningful cleaning sessions ($\ge 5\text{ m}^2$ area mopped and $\ge 50\text{ mL}$ water used). Error clears, dock tests, or tank removals with near-zero usage will never distort or zero out the learned consumption rate or waste ratio.
- **Strict Physical Rate Bounds**: Implemented strict physical boundaries for consumption rate ($[0.5, 15.0]\text{ mL/m}^2$, default 2.0) and waste recovery ratio ($[0.2, 2.5]$, default 0.5) with automatic self-healing for any previously corrupted state in `.storage`.
- **Real-Time In-Progress Session Metrics**: `sensor.<vacuum>_water_remaining_volume`, `sensor.<vacuum>_water_remaining_pct`, `sensor.<vacuum>_waste_tank_volume`, and `sensor.<vacuum>_waste_tank_pct` now dynamically reflect real-time cleaning usage while the robot is actively mopping.
- **Dock Error Keyword Expansion**: Added explicit support for `"empty_water_tank"`, `"empty water tank"`, `"empty_clean_tank"`, `"empty clean tank"`, and variations.

## [1.2.3] - 2026-10-25

### Fixed
- **Clean Tank Fill % and Volume Alignment**: Resolved issue where large clean tanks (e.g., 4,000 mL) displayed misaligned remaining volume (e.g. 20 mL) at 100% full.
- **Physical Reserve Bounding (25% Tank Capacity Cap)**: Bounded learned clean and dirty reserve volumes to a maximum of 25% of the total tank capacity ($0.25 \times C_{\text{capacity}}$). Physical dock sensors trip when the tank is near depletion (typically 5-15% residual volume). Early warnings, dock errors, or tank unseating can no longer inflate reserve values and collapse usable capacity.
- **Corrupted Reserve Self-Healing**: Automatically sanitizes existing on-disk reserve data upon load and computation. Any learned reserve exceeding 25% of total capacity is auto-reset to `0.0 mL`, restoring full tank capacity immediately without requiring manual file deletion.
- **Warning Threshold Guard for Reserve Learning**: Reserve learning now only triggers if the robot vacuum has completed substantial cleaning ($\ge 35\%$ of tank capacity used). Warnings received on a full or nearly full tank are treated as dock errors or tank removals and ignored for reserve learning.
- **Clear Prediction Model Enhancement**: `clear_prediction_model` now resets learned reserve volumes (`clean_reserve_ml = 0.0`, `dirty_reserve_ml = 0.0`, `warning_cycles = 0`) alongside the adaptive consumption and waste models.
- **Options Update Listener**: Config entry now registers an update listener to immediately reload without requiring a Home Assistant restart when changing tank capacities in the UI.
- **Capacity Parsing & Range Support**: Added auto-scaling for tank capacity inputs entered in Liters ($\le 15.0 \text{ L} \to \times 1000 \text{ mL}$), strip formatting commas (e.g. `4,000`), and expanded `NumberSelector` bounds up to 10,000 mL.

## [1.2.2] - 2026-10-18

### Fixed
- Fixed dock error parsing keywords so cleared and ok states (`clean water ok`, `clean_water_ok`, `clean water full`, `dirty water empty`, `waste_tank_empty`, etc.) are recognized as non-errors, preventing false error latching.
- Fixed hardware cleared transitions: direct error-to-ok transitions now properly trigger model calibration against effective clean capacity and effective dirty capacity.
- Added `detection_source` and `cycles_observed` attributes to volume sensors (`sensor.<vacuum>_water_remaining_volume` and `sensor.<vacuum>_waste_tank_volume`) for parity with percentage sensors.
- Harmonized TypeScript detection with Home Assistant priority logic.
- Guarded all boundary conditions for negative usage, zero/negative tank capacities, and reserve exceeding total capacity.

## [1.2.1] - 2026-10-17

### Fixed
- Fixed dock error parsing incorrectly classifying normal dock/water status messages (`clean water ok`, `clean_water_ok`, `clean_water_tank_full`, `water_box_ok`, `dirty water empty`, `waste_tank_empty`, `dirty_tank_ok`, etc.) as error conditions.
- Fixed direct hardware state transition detection: when a companion sensor or dock error transitions from error (True) to ok (False), refills and waste empties are now recognized immediately, resetting volume readings even if latch was pending.
- Added comprehensive extra state attributes to `sensor.<vacuum>_water_remaining_volume` and `sensor.<vacuum>_waste_tank_volume` (tank capacity, effective capacity, reserve volume, current percentage, and usage), ensuring fill % and volume mL readings align with total clarity.
- Updated companion bridge UI and documentation to reflect water remaining and waste volume entities.

## [1.2.0] - 2026-10-16

### Fixed
- Fixed tank fill percentage and volume mL alignment across all operational states. Fill % and volume now calculate consistently against effective usable capacity ($C_{\text{capacity}} - R_{\text{reserve}}$).
- Fixed state transition race condition when dock/tank error clears from `error` to `ok`. Refill and waste empty evaluation now occurs before warning threshold checks, ensuring unlatched warning states upon tank refill and emptying.
- Fixed warning latch clearing when refill or empty occurs without accumulated cleaning usage.
- Added automatic fallback to `status_entity` when dedicated `dock_error_entity` is not configured, parsing dock/water error states seamlessly.
- Expanded non-error dock states to include `charging`, `docked`, `idle`, `ready`, `standby`, `cleared`, `normal`, and `ok`.
- Added extra state attributes to `sensor.<vacuum>_water_consumption_rate` and `sensor.<vacuum>_dirty_water_fill_rate` entities.

## [1.1.0] - 2026-10-10

### Added
- Added `sensor.<vacuum>_water_consumption_rate` entity measuring real-time water consumption rate in mL/m².
- Added `sensor.<vacuum>_dirty_water_fill_rate` entity measuring dirty water fill rate in mL/m².
- Exposed baseline rate and intensity-adjusted effective rate calculations in sensor attributes.

## [1.0.0] - 2026-10-06

### Added
- Initial release of Vacuum Water Level integration
- Adaptive water consumption estimation based on cleaned area, mop intensity, and mop mode
- Mop washing event tracking with learnable wash volume
- Independent waste water tracking with learnable waste-to-clean ratio
- Reserve volume learning using EWMA for water low and waste tank full warnings
- Effective capacity calculation (actual capacity - learned reserve)
- Vendor-neutral companion entity auto-discovery
- Config flow with two-step setup (vacuum selection + companion entity discovery)
- Options flow for editing all configuration after setup
- Support for multiple vacuums (one config entry per vacuum)
- Native Home Assistant entities (sensors, binary sensors, buttons)
- Persistence using Home Assistant storage (survives restart, reload, upgrade, backup restore)
- Detection priority for cleaning state, water low, waste full, refill, and waste empty
- Prediction diagnostics sensor with full model state
- Clear prediction model button (preserves reserve learning)
- Comprehensive pytest test suite covering all critical paths
- HACS-ready repository structure
- Translations (English)

### Supported Vendors
- Roborock, Dreame, Ecovacs, Narwal, Xiaomi, Eufy, Samsung, and future vendors
- No vendor-specific logic is hardcoded; all discovery is heuristic
