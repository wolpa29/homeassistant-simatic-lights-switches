# Copyright © 2026 Paul Wolfmajer
# SPDX-License-Identifier: GPL-3.0-only

"""Passive estimates with simulated monotonic time and no Home Assistant instance."""

import sys
import unittest
from pathlib import Path

# Test the same module directly or from the unpacked package in tests/run.sh.
root = Path(__file__).resolve().parents[1]
if not (root / "custom_components").is_dir():
    root = Path("/src")
sys.path.insert(0, str(root / "custom_components" / "simatic"))
from position import PositionEstimator, validate_position

CONFIG = {
    "estimate_position": True,
    "height_cm": 200,
    "travel_up_s": 10,
    "travel_down_s": 8,
    "delay_up_s": 0.5,
}


class PositionTests(unittest.TestCase):
    def setUp(self):
        self.blind = PositionEstimator(CONFIG)

    def test_opt_in_and_limits(self):
        validate_position({})
        validate_position({"estimate_position": False})
        with self.assertRaises(ValueError):
            PositionEstimator({})
        for key in ("height_cm", "travel_up_s", "travel_down_s", "delay_up_s"):
            with (
                self.subTest(key=key),
                self.assertRaisesRegex(ValueError, "invalid_position"),
            ):
                validate_position({k: v for k, v in CONFIG.items() if k != key})
        for key, limits, bad in (
            ("height_cm", (0.1, 2000), [0, -1, 2001]),
            ("travel_up_s", (1, 900), [0.99, 901]),
            ("travel_down_s", (1, 900), [0.99, 901]),
            ("delay_start_s", (0, 30), [-0.1, 30.1]),
            ("delay_up_s", (0, 30), [-0.1, 30.1]),
            ("delay_down_s", (0, 30), [-0.1, 30.1]),
            ("target_position_enabled", (True, False), [0, 1]),
            ("estimate_position", (True, False), [0, 1]),
        ):
            for value in limits:
                validate_position(CONFIG | {key: value})
            for value in bad + [None, "1", float("inf"), float("nan")]:
                with (
                    self.subTest(key=key, bad=value),
                    self.assertRaisesRegex(ValueError, "invalid_position"),
                ):
                    validate_position(CONFIG | {key: value})
            if key not in ("estimate_position", "target_position_enabled"):
                with self.assertRaises(ValueError):
                    validate_position(CONFIG | {key: True})

    def test_external_config_persisted_limits_and_exclusive_source(self):
        source = {
            "position_entity": "sensor.opening_2",
            "position_closed": 0,
            "position_open": 100,
            "target_position_enabled": True,
        }
        validate_position(source)
        validate_position(
            source
            | {
                "position_closed": 130.5,
                "position_open": -5.0,
                "position_entity": "input_number.shade",
            }
        )
        for key in ("position_closed", "position_open", "position_entity"):
            with self.subTest(key=key), self.assertRaises(ValueError):
                validate_position({k: v for k, v in source.items() if k != key})
        for key, bad in (
            (
                "position_entity",
                ["", "sensor.", "sensor.invalid__id", "cover.self", "sensor.a.b"],
            ),
            ("position_closed", [100, 1e101]),
            ("position_open", [0, -1e101]),
            ("height_cm", [-1, 2001]),
            ("sensor_max_age_s", [0.99, 3601]),
            ("sensor_timeout_s", [0, 30.1]),
            ("max_runtime_s", [0.9, 901]),
            ("estimate_position", [0, 1]),
        ):
            for value in bad + [None, True, "1", float("inf"), float("nan")]:
                with (
                    self.subTest(key=key, bad=value),
                    self.assertRaisesRegex(ValueError, "invalid_sensor"),
                ):
                    validate_position(source | {key: value})
        with self.assertRaisesRegex(ValueError, "invalid_sensor"):
            validate_position(source | CONFIG)
        with self.assertRaisesRegex(ValueError, "invalid_sensor"):
            validate_position(source | {"target_position_enabled": 1})

    def test_target_option_requires_position_source(self):
        validate_position({"target_position_enabled": False})
        for data in ({}, {"estimate_position": False}):
            with self.assertRaisesRegex(ValueError, "invalid_position"):
                validate_position(data | {"target_position_enabled": True})

    def test_new_defaults_preserve_existing_timing(self):
        self.blind.calibrate(100)
        self.blind.sample("down", 10)
        self.assertEqual(self.blind.deadline(0), 18)
        self.blind.sample("down", 14)
        self.blind.sample("up", 18)
        self.assertEqual(self.blind.deadline(100), 28.5)

    def test_delays_only_once_per_leg_and_at_applicable_end(self):
        blind = PositionEstimator(CONFIG | {"delay_start_s": 0.25, "delay_down_s": 1})
        blind.calibrate(100)
        blind.sample("down", 10)
        self.assertEqual(blind.deadline(75), 13.25)
        for when in (10.01, 10.25, 11, 11.25):
            blind.sample("down", when)
            self.assertEqual(blind.percent, 100)
        blind.sample("idle", 13.25)
        self.assertEqual(blind.percent, 75)
        blind.sample("down", 15)
        self.assertEqual(blind.deadline(50), 17.25)
        blind.sample("down", 17.25)
        self.assertEqual(blind.percent, 50)
        blind.sample("down", 21.25)
        self.assertEqual(blind.percent, 0)
        blind.sample("up", 22)
        self.assertEqual(blind.deadline(10), 23.75)
        blind.sample("idle", 23.75)
        self.assertEqual(blind.percent, 10)
        blind.sample("up", 24)
        self.assertEqual(blind.deadline(20), 25.25)

    def test_short_pulses_and_reversal_restart_delay(self):
        blind = PositionEstimator(CONFIG | {"delay_start_s": 0.25})
        blind.calibrate(50)
        blind.sample("down", 10)
        blind.sample("idle", 10.1)
        blind.sample("down", 10.2)
        blind.sample("up", 10.3)
        blind.sample("up", 10.5)
        self.assertEqual(blind.percent, 50)
        self.assertAlmostEqual(blind.deadline(60), 11.55)
        blind.sample("down", 11.55)
        self.assertAlmostEqual(blind.percent, 60)
        self.assertAlmostEqual(blind.deadline(50), 12.6)
        blind.sample("idle", 12.6)
        self.assertAlmostEqual(blind.percent, 50)

    def test_unknown_origin_requires_all_down_delays_and_actual_samples(self):
        blind = PositionEstimator(CONFIG | {"delay_start_s": 0.25, "delay_down_s": 1})
        for when in (0, 4, 8, 9.24):
            blind.sample("down", when)
            self.assertIsNone(blind.percent)
            self.assertIsNone(blind.deadline(50))
        self.assertIsNone(blind.projected_percent(9.25))
        blind.sample("down", 9.25)
        self.assertEqual(blind.percent, 0)
        self.assertEqual(blind.projected_percent(9.5), 0)
        self.assertIsNone(blind.deadline(0))

    def test_deadline_requires_valid_target_in_original_direction(self):
        self.assertIsNone(self.blind.deadline(25))
        self.blind.calibrate(60.25)
        self.assertIsNone(self.blind.deadline(25))
        self.blind.sample("up", 10)
        for invalid in (None, float("inf"), float("nan"), 101, "70", 60.25, 40):
            self.assertIsNone(self.blind.deadline(invalid))
        self.assertAlmostEqual(self.blind.deadline(65), 10.475)
        self.blind.sample("up", 11)
        self.assertAlmostEqual(self.blind.deadline(65), 10.475)
        self.blind.sample("down", 12)
        for invalid in (True, False, -1, 80.25, 81):
            self.assertIsNone(self.blind.deadline(invalid))
        self.assertAlmostEqual(self.blind.deadline(75), 12.42)
        self.blind.sample("down", 13)
        self.assertAlmostEqual(self.blind.deadline(75), 12.42)
        self.blind.sample("idle", 14)
        self.assertIsNone(self.blind.deadline(50))

    def test_projection_is_read_only_and_respects_clock_gaps(self):
        self.blind.calibrate(50)
        self.assertEqual(self.blind.projected_percent(1000), 50)
        self.blind.sample("up", 10)
        self.assertEqual(self.blind.projected_percent(13), 80)
        self.assertEqual(self.blind.projected_percent(11), 60)
        self.assertEqual(self.blind.percent, 50)
        for invalid in (9, 14.01, float("nan"), float("inf")):
            self.assertIsNone(self.blind.projected_percent(invalid))
        self.blind.sample("up", 14.01)
        self.assertIsNone(self.blind.percent)
        self.assertIsNone(self.blind.deadline(75))
        self.blind.sample(None, 15)
        self.assertIsNone(self.blind.projected_percent(15))

    def test_deadline_projection_and_stop_use_same_unrounded_model(self):
        for direction, origin, target in (
            ("up", 0, 22.8),
            ("down", 100, 78.2),
            ("up", 68.2, 100),
            ("down", 32.5, 0),
        ):
            with self.subTest(direction=direction, origin=origin, target=target):
                blind = PositionEstimator(
                    CONFIG | {"delay_start_s": 0.2, "delay_down_s": 0.3}
                )
                blind.calibrate(origin)
                blind.sample(direction, 234567.8)
                end = blind.deadline(target)
                self.assertAlmostEqual(blind.projected_percent(end), target)
                self.assertEqual(blind.percent, origin)
                blind.sample("idle", end)
                if target in (0, 100):
                    self.assertEqual(blind.percent, target)
                else:
                    self.assertAlmostEqual(blind.percent, target)

    def test_partial_trip_without_reference_stays_unknown(self):
        self.blind.sample("idle", 0)
        self.blind.sample("up", 100)
        self.blind.sample("idle", 104)
        self.assertIsNone(self.blind.percent)
        self.assertIsNone(self.blind.height_cm)
        self.assertFalse(self.blind.moving)

    def test_observed_full_trip_from_unknown_includes_delay(self):
        for when in (0, 4, 8, 10, 10.49):
            self.blind.sample("up", when)
            self.assertIsNone(self.blind.percent)
        self.blind.sample("idle", 10.5)
        self.assertEqual(self.blind.percent, 100)
        self.assertEqual(self.blind.height_cm, 200)

    def test_interrupted_motion_cannot_establish_a_reference(self):
        for direction, when in (
            ("down", 0),
            ("idle", 4),
            ("down", 5),
            ("up", 9),
            ("down", 10),
            ("down", 14),
        ):
            self.blind.sample(direction, when)
            self.assertIsNone(self.blind.percent)
        self.blind.sample("down", 18)
        self.assertEqual(self.blind.percent, 0)
        self.assertTrue(self.blind.moving)
        self.blind.sample("idle", 19)
        self.assertFalse(self.blind.moving)

    def test_delay_only_on_lift_from_closed(self):
        self.blind.calibrate(0)
        self.blind.sample("up", 0)
        self.blind.sample("up", 0.4)
        self.assertEqual(self.blind.percent, 0)
        self.blind.sample("idle", 1.5)
        self.assertEqual(self.blind.percent, 10)
        self.blind.sample("up", 50)
        self.blind.sample("idle", 50.5)
        self.assertEqual(self.blind.percent, 15)
        self.assertEqual(self.blind.height_cm, 30)

    def test_direction_change_charges_previous_interval_once(self):
        self.blind.calibrate(50)
        self.blind.sample("up", 10)
        self.blind.sample("down", 12)
        self.assertEqual(self.blind.percent, 70)
        self.blind.sample("idle", 14)
        self.blind.sample("idle", 300)
        self.assertEqual(self.blind.percent, 45)

    def test_clamping_does_not_clear_feedback(self):
        self.blind.calibrate(98)
        self.blind.sample("up", 0)
        self.blind.sample("up", 1)
        self.assertEqual(self.blind.percent, 100)
        self.assertTrue(self.blind.moving)
        self.blind.sample("down", 3)
        for when in (7, 11, 12):
            self.blind.sample("down", when)
        self.assertTrue(self.blind.moving)
        self.assertEqual(self.blind.percent, 0)
        self.assertEqual(self.blind.height_cm, 0)

    def test_outage_and_contradiction_discard_position(self):
        for signal in (None, "both"):
            self.blind.calibrate(70)
            self.blind.sample("down", 0)
            self.blind.sample(signal, 2)
            self.assertFalse(self.blind.moving)
            self.blind.sample("idle", 3)
            self.assertIsNone(self.blind.percent)
            self.blind.sample(None, 4)

    def test_gap_resets_even_when_still_moving(self):
        self.blind.calibrate(100)
        self.blind.sample("down", 0)
        self.blind.sample("down", 4.1)
        self.assertIsNone(self.blind.percent)
        self.assertTrue(self.blind.moving)
        self.blind.sample("down", 8)
        self.assertIsNone(self.blind.percent)
        self.blind.sample("idle", 13)
        self.assertIsNone(self.blind.percent)

    def test_invalid_clock_is_not_integrated(self):
        for invalid in (5, float("nan"), float("inf")):
            blind = PositionEstimator(CONFIG)
            blind.calibrate(50)
            blind.sample("up", 6)
            blind.sample("idle", invalid)
            self.assertIsNone(blind.percent)

    def test_calibration_only_with_valid_position_at_rest(self):
        self.blind.calibrate(41.8)
        for invalid in (True, -1, 100.1, "10", None, float("inf"), float("nan")):
            with self.assertRaises(ValueError):
                self.blind.calibrate(invalid)
        self.blind.sample("up", 1)
        with self.assertRaises(ValueError):
            self.blind.calibrate(100)
        self.assertEqual(self.blind.percent, 41.8)

    def test_measured_short_run(self):
        blind = PositionEstimator(
            CONFIG
            | {
                "height_cm": 235,
                "travel_up_s": 235 / 3.98,
                "travel_down_s": 235 / 3.98,
            }
        )
        blind.calibrate(100)
        blind.sample("down", 0)
        blind.sample("idle", 1.90)
        self.assertAlmostEqual(blind.height_cm, 227.438)
        self.assertEqual(round(blind.percent), 97)


if __name__ == "__main__":
    unittest.main(verbosity=2)
