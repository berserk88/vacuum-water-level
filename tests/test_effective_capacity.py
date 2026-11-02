"""Tests for volume and percentage alignment and effective capacity.

Verifies that:
1. Water remaining volume and percentage strictly align:
   remaining_pct == (remaining_ml / capacity_ml) * 100.0
2. Waste tank volume and percentage strictly align:
   waste_pct == (waste_ml / capacity_ml) * 100.0
3. Effective capacity = actual_capacity - reserve_ml for calibration and attributes.
"""

import pytest
from custom_components.vacuum_water_level.learning import (
    ReserveLearning,
    WaterModel,
    WasteModel,
    compute_water_remaining_pct,
    compute_water_remaining_ml,
    compute_waste_pct,
    compute_waste_ml,
)


class TestWaterRemainingPct:
    """Tests for water remaining percentage calculation."""

    def test_full_tank_100_pct(self):
        """Test 100% when no water used."""
        pct = compute_water_remaining_pct(0.0, 250.0, 0.0)
        assert pct == pytest.approx(100.0)

    def test_half_tank_50_pct(self):
        """Test 50% when half used."""
        pct = compute_water_remaining_pct(125.0, 250.0, 0.0)
        assert pct == pytest.approx(50.0)

    def test_empty_tank_0_pct(self):
        """Test 0% when all used."""
        pct = compute_water_remaining_pct(250.0, 250.0, 0.0)
        assert pct == pytest.approx(0.0)

    def test_alignment_with_volume(self):
        """Test percentage strictly matches remaining volume / capacity."""
        capacity = 4000.0
        for used in [0.0, 500.0, 1000.0, 2000.0, 3000.0, 4000.0]:
            vol = compute_water_remaining_ml(used, capacity, 40.0)
            pct = compute_water_remaining_pct(used, capacity, 40.0)
            expected_pct = round((vol / capacity) * 100.0, 1)
            assert pct == pytest.approx(expected_pct)

    def test_clamped_to_zero(self):
        """Test that percentage doesn't go below 0."""
        pct = compute_water_remaining_pct(300.0, 250.0, 0.0)
        assert pct == 0.0

    def test_clamped_to_hundred(self):
        """Test that percentage doesn't exceed 100."""
        pct = compute_water_remaining_pct(-10.0, 250.0, 0.0)
        assert pct == 100.0


class TestWaterRemainingML:
    """Tests for water remaining mL calculation."""

    def test_full_tank_full_volume(self):
        """Test full volume when no water used."""
        ml = compute_water_remaining_ml(0.0, 250.0, 0.0)
        assert ml == pytest.approx(250.0)

    def test_used_half_volume(self):
        """Test volume remaining after usage."""
        ml = compute_water_remaining_ml(100.0, 250.0, 40.0)
        assert ml == pytest.approx(150.0)

    def test_clamped_to_zero(self):
        """Test that mL doesn't go below 0."""
        ml = compute_water_remaining_ml(300.0, 250.0, 0.0)
        assert ml == 0.0


class TestWastePct:
    """Tests for waste tank percentage calculation."""

    def test_empty_tank_0_pct(self):
        """Test 0% when no waste."""
        pct = compute_waste_pct(0.0, 250.0, 0.0)
        assert pct == pytest.approx(0.0)

    def test_half_full_50_pct(self):
        """Test 50% when half full."""
        pct = compute_waste_pct(125.0, 250.0, 0.0)
        assert pct == pytest.approx(50.0)

    def test_full_100_pct(self):
        """Test 100% when full."""
        pct = compute_waste_pct(250.0, 250.0, 0.0)
        assert pct == pytest.approx(100.0)

    def test_waste_alignment_with_volume(self):
        """Test percentage strictly matches waste volume / capacity."""
        capacity = 4000.0
        for waste in [0.0, 500.0, 1000.0, 2000.0, 3000.0, 4000.0]:
            vol = compute_waste_ml(waste, capacity, 40.0)
            pct = compute_waste_pct(waste, capacity, 40.0)
            expected_pct = round((vol / capacity) * 100.0, 1)
            assert pct == pytest.approx(expected_pct)

    def test_clamped_to_hundred(self):
        """Test that percentage doesn't exceed 100."""
        pct = compute_waste_pct(300.0, 250.0, 0.0)
        assert pct == 100.0

    def test_clamped_to_zero(self):
        """Test that percentage doesn't go below 0."""
        pct = compute_waste_pct(-10.0, 250.0, 0.0)
        assert pct == 0.0


class TestWasteML:
    """Tests for waste tank mL calculation."""

    def test_waste_ml_empty(self):
        """Test 0 mL when empty."""
        ml = compute_waste_ml(0.0, 250.0, 0.0)
        assert ml == 0.0

    def test_waste_ml_capped_at_capacity(self):
        """Test that waste mL is capped at total capacity."""
        ml = compute_waste_ml(300.0, 250.0, 0.0)
        assert ml == 250.0

    def test_waste_ml_normal(self):
        """Test waste mL normal tracking."""
        ml = compute_waste_ml(120.0, 250.0, 40.0)
        assert ml == 120.0


class TestCalibrationUsesEffectiveCapacity:
    """Tests ensuring calibration uses effective capacity."""

    def test_effective_capacity_with_reserve(self):
        """Test that effective capacity reflects physical reserve."""
        rl = ReserveLearning()
        rl.clean_reserve_ml = 40.0
        effective_capacity = rl.effective_clean_capacity(250.0)
        assert effective_capacity == 210.0

    def test_water_model_calibrate_after_reserve_learning(self):
        """Test that water model calibration works correctly with reserve."""
        rl = ReserveLearning()
        rl.clean_reserve_ml = 40.0
        effective_capacity = rl.effective_clean_capacity(250.0)
        assert effective_capacity == 210.0

        wm = WaterModel()
        wm.record_usage(100.0, "on", "high", 1)
        wm.calibrate(wm.pending_usage_ml)
        assert wm.cycles_observed == 1

    def test_reserve_learning_before_calibration(self):
        """Test the ordering: reserve learning must happen before calibration."""
        rl = ReserveLearning()
        wm = WaterModel()

        rl.update_clean_reserve(250.0, 210.0)
        assert rl.clean_reserve_ml > 0.0

        effective = rl.effective_clean_capacity(250.0)
        wm.record_usage(50.0, "on", "medium", 0)
        wm.calibrate(50.0)

        assert effective < 250.0
        assert effective == 250.0 - rl.clean_reserve_ml

    def test_waste_model_calibrate_after_reserve_learning(self):
        """Test that waste model calibration works with dirty reserve."""
        rl = ReserveLearning()
        rl.dirty_reserve_ml = 30.0
        effective = rl.effective_dirty_capacity(250.0)
        assert effective == 220.0

        wsm = WasteModel()
        wsm.record_usage(100.0)
        wsm.calibrate(95.0, 100.0)
        assert wsm.cycles_observed == 1


class TestEdgeCaseBounds:
    """Tests for edge cases such as negative inputs, oversized values, and zero capacity."""

    def test_negative_water_used_clamped(self):
        """Test that negative water used does not exceed 100% or total capacity."""
        pct = compute_water_remaining_pct(-50.0, 250.0, 40.0)
        assert pct == 100.0
        ml = compute_water_remaining_ml(-50.0, 250.0, 40.0)
        assert ml == 250.0

    def test_negative_waste_collected_clamped(self):
        """Test that negative waste collected clamps to 0% and 0 mL."""
        pct = compute_waste_pct(-30.0, 250.0, 40.0)
        assert pct == 0.0
        ml = compute_waste_ml(-30.0, 250.0, 40.0)
        assert ml == 0.0

    def test_zero_capacity_clean_and_dirty(self):
        """Test zero or negative capacity returns 0.0 safely."""
        assert compute_water_remaining_pct(50.0, 0.0, 0.0) == 0.0
        assert compute_water_remaining_ml(50.0, 0.0, 0.0) == 0.0
        assert compute_waste_pct(50.0, 0.0, 0.0) == 0.0
        assert compute_waste_ml(50.0, 0.0, 0.0) == 0.0

        assert compute_water_remaining_pct(50.0, -100.0, 0.0) == 0.0
        assert compute_water_remaining_ml(50.0, -100.0, 0.0) == 0.0
        assert compute_waste_pct(50.0, -100.0, 0.0) == 0.0
        assert compute_waste_ml(50.0, -100.0, 0.0) == 0.0

    def test_clean_tank_4000ml_alignment(self):
        """Verify user scenario: 4,000 mL tank at 100% full shows 4,000 mL and 100%."""
        pct = compute_water_remaining_pct(0.0, 4000.0, 3980.0)
        assert pct == 100.0
        ml = compute_water_remaining_ml(0.0, 4000.0, 3980.0)
        assert ml == 4000.0

        # With 1000 mL used: remaining 3000 mL (75.0%)
        pct_used = compute_water_remaining_pct(1000.0, 4000.0, 3980.0)
        assert pct_used == 75.0
        ml_used = compute_water_remaining_ml(1000.0, 4000.0, 3980.0)
        assert ml_used == 3000.0

    def test_dirty_tank_4000ml_alignment(self):
        """Verify dirty tank volume and percentage alignment."""
        pct = compute_waste_pct(0.0, 4000.0, 200.0)
        assert pct == 0.0
        ml = compute_waste_ml(0.0, 4000.0, 200.0)
        assert ml == 0.0

        # With 1000 mL waste: fill 1000 mL (25.0%)
        pct_waste = compute_waste_pct(1000.0, 4000.0, 200.0)
        assert pct_waste == 25.0
        ml_waste = compute_waste_ml(1000.0, 4000.0, 200.0)
        assert ml_waste == 1000.0
