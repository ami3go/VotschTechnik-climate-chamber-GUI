"""Profiles page temperature preview (display only, never used for execution)."""
from __future__ import annotations

import unittest
from decimal import Decimal as D

from chamber_web.domain.profile import ProfileStep
from chamber_web.pages.profiles import profile_preview_points


def step(n, target, *, up=None, down=None, stabilize=0, dwell=600, enabled=True):
    return ProfileStep(step=n, enabled=enabled, target_temperature_c=D(target),
                       ramp_up_c_per_min=None if up is None else D(up),
                       ramp_down_c_per_min=None if down is None else D(down),
                       tolerance_c=D(1), stabilize_s=D(stabilize), dwell_s=D(dwell),
                       reach_timeout_s=D(3600), notes="")


class PreviewTests(unittest.TestCase):
    def test_ramps_use_the_matching_gradient_and_holds_add_stabilize_and_dwell(self):
        points, total = profile_preview_points([
            step(1, 25, dwell=600),                        # 10 min hold
            step(2, 85, up=2, stabilize=60, dwell=540),    # 30 min ramp, 10 min hold
            step(3, -15, up=99, down=5, dwell=300),        # 20 min ramp down, 5 min hold
        ])
        self.assertEqual(points, [[0.0, 25.0], [10.0, 25.0], [40.0, 85.0], [50.0, 85.0],
                                  [70.0, -15.0], [75.0, -15.0]])
        self.assertAlmostEqual(total, 75.0)

    def test_missing_gradient_is_an_immediate_change_and_disabled_steps_are_skipped(self):
        points, total = profile_preview_points([
            step(1, 20, dwell=60), step(2, 90, dwell=60, enabled=False), step(3, 40, dwell=60)])
        self.assertEqual(points, [[0.0, 20.0], [1.0, 20.0], [1.0, 40.0], [2.0, 40.0]])
        self.assertAlmostEqual(total, 2.0)

    def test_empty_profile(self):
        self.assertEqual(profile_preview_points([]), ([], 0.0))


if __name__ == "__main__":
    unittest.main()
