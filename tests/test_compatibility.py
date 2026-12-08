"""Lock mode compatibility matrix and escalation ordering."""

import unittest

from catalog_lock_validator.compatibility import (
    MODE_ORDER,
    is_escalation,
    modes_conflict,
)
from catalog_lock_validator.models import LockMode


class CompatibilityMatrixTests(unittest.TestCase):
    def test_eight_modes_ordered_weak_to_strong(self):
        self.assertEqual(len(MODE_ORDER), 8)
        self.assertIs(MODE_ORDER[0], LockMode.ACCESS_SHARE)
        self.assertIs(MODE_ORDER[-1], LockMode.ACCESS_EXCLUSIVE)

    def test_matrix_is_symmetric(self):
        for requested in LockMode:
            for existing in LockMode:
                self.assertEqual(
                    modes_conflict(requested, existing),
                    modes_conflict(existing, requested),
                    msg="asymmetric conflict for {0} vs {1}".format(
                        requested.value, existing.value
                    ),
                )

    def test_access_exclusive_conflicts_with_every_mode(self):
        for mode in LockMode:
            self.assertTrue(
                modes_conflict(LockMode.ACCESS_EXCLUSIVE, mode),
                "access_exclusive must conflict with {0}".format(mode.value),
            )

    def test_share_compatibility_rules(self):
        self.assertFalse(modes_conflict(LockMode.SHARE, LockMode.SHARE))
        self.assertTrue(modes_conflict(LockMode.EXCLUSIVE, LockMode.SHARE))
        self.assertTrue(modes_conflict(LockMode.SHARE, LockMode.EXCLUSIVE))
        self.assertTrue(
            modes_conflict(LockMode.SHARE_UPDATE_EXCLUSIVE, LockMode.SHARE)
        )
        # Share-update-exclusive conflicts with its own mode (PG matrix).
        self.assertTrue(
            modes_conflict(
                LockMode.SHARE_UPDATE_EXCLUSIVE,
                LockMode.SHARE_UPDATE_EXCLUSIVE,
            )
        )

    def test_access_share_only_conflicts_with_access_exclusive(self):
        for mode in LockMode:
            expected = mode is LockMode.ACCESS_EXCLUSIVE
            self.assertEqual(
                modes_conflict(LockMode.ACCESS_SHARE, mode),
                expected,
                msg="access_share vs {0}".format(mode.value),
            )

    def test_escalation_requires_strictly_stronger_mode(self):
        self.assertTrue(is_escalation(LockMode.SHARE, LockMode.EXCLUSIVE))
        self.assertTrue(
            is_escalation(LockMode.ROW_SHARE, LockMode.ACCESS_EXCLUSIVE)
        )
        self.assertTrue(is_escalation(LockMode.ACCESS_SHARE, LockMode.SHARE))
        self.assertFalse(is_escalation(LockMode.EXCLUSIVE, LockMode.SHARE))
        self.assertFalse(is_escalation(LockMode.SHARE, LockMode.SHARE))


if __name__ == "__main__":
    unittest.main()
