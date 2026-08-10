"""Reproducible Sprint 6 lifecycle acceptance gate."""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from tests.test_memory_lifecycle import TestMemoryLifecycle


CASES = (
    "test_new_memory_is_active",
    "test_repeated_valid_memory_is_promoted",
    "test_old_unused_memory_is_archived_and_not_searchable",
    "test_ttl_exceeded_memory_is_expired",
    "test_promoted_stale_memory_still_fails_revalidation",
)


def main():
    suite = unittest.TestSuite(TestMemoryLifecycle(name) for name in CASES)
    result = unittest.TextTestRunner(verbosity=2).run(suite)
    print("\nSprint 6 acceptance:", "PASS" if result.wasSuccessful() else "FAIL")
    print("Safety contract: PROMOTED never bypasses current-state revalidation")
    return 0 if result.wasSuccessful() else 1


if __name__ == "__main__":
    raise SystemExit(main())
