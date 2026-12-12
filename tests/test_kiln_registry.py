"""Independent unit tests for kiln_registry SQLite WAL ledger and concurrency guards."""

from __future__ import annotations

from decimal import Decimal
from pathlib import Path
import tempfile
import unittest

from gypsum_kettle.kiln_registry import (
    BatchCommitRecord,
    IdempotencyConflictError,
    KilnRegistryService,
    KilnRuleVersion,
    OptimisticLockError,
    QuarantineShardRecord,
    VersionNotFoundError,
)


class TestKilnRegistry(unittest.TestCase):
    def setUp(self) -> None:
        self.reg = KilnRegistryService(":memory:")
        self.reg.register_rule_version(KilnRuleVersion("v1", "KETTLE-01", base_steam_bar=4.2), activate=True)

    def tearDown(self) -> None:
        self.reg.close()

    def test_wal_mode_enabled_on_disk_database(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            db_path = str(Path(tmpdir) / "kettle_wal.db")
            disk_reg = KilnRegistryService(db_path=db_path)
            try:
                self.assertEqual(disk_reg.journal_mode, "wal")
                disk_reg.register_rule_version(KilnRuleVersion("v1", "KETTLE-DISK"), activate=True)
                self.assertEqual(disk_reg.get_active_rule("KETTLE-DISK").version_id, "v1")
            finally:
                disk_reg.close()

    def test_idempotent_batch_commit_returns_existing_without_duplicate(self) -> None:
        commit = BatchCommitRecord(
            "KETTLE-01:LOT-01:v1", "LOT-01", "KETTLE-01", "v1",
            "digest-abc123", Decimal("94.45"), Decimal("1.35"), 12,
        )
        saved_first, created_first = self.reg.record_batch_commit(commit)
        saved_second, created_second = self.reg.record_batch_commit(commit)
        self.assertTrue(created_first)
        self.assertFalse(created_second)
        self.assertEqual(saved_first.created_seq, saved_second.created_seq)

    def test_idempotency_conflict_raises_on_mismatched_digest(self) -> None:
        commit_a = BatchCommitRecord(
            "KETTLE-01:LOT-02:v1", "LOT-02", "KETTLE-01", "v1",
            "digest-original", Decimal("94.20"), Decimal("1.40"), 10,
        )
        commit_b = BatchCommitRecord(
            "KETTLE-01:LOT-02:v1", "LOT-02", "KETTLE-01", "v1",
            "digest-tampered", Decimal("91.00"), Decimal("3.10"), 10,
        )
        self.reg.record_batch_commit(commit_a)
        with self.assertRaises(IdempotencyConflictError):
            self.reg.record_batch_commit(commit_b)

    def test_checkpoint_cas_rejects_stale_revision_without_mutating_state(self) -> None:
        cp0 = self.reg.get_checkpoint("KETTLE-01")
        cp1 = self.reg.update_checkpoint_cas(
            "KETTLE-01", "v1", cp0.revision, 1, Decimal("0"), Decimal("4.32"), Decimal("94.40"),
        )
        self.assertEqual(cp1.revision, cp0.revision + 1)
        with self.assertRaises(OptimisticLockError):
            self.reg.update_checkpoint_cas(
                "KETTLE-01", "v1", cp0.revision, 2, Decimal("0"), Decimal("4.99"), Decimal("90.00"),
            )
        after = self.reg.get_checkpoint("KETTLE-01")
        self.assertEqual(after.steam_target_bar, Decimal("4.32"))
        self.assertEqual(after.revision, cp1.revision)

    def test_version_activation_and_atomic_rollback_advances_checkpoint(self) -> None:
        self.reg.register_rule_version(KilnRuleVersion("v2", "KETTLE-01", base_steam_bar=4.5), activate=True)
        self.assertEqual(self.reg.get_active_rule("KETTLE-01").version_id, "v2")
        self.assertEqual(self.reg.get_rule_version("v1").status, "SUPERSEDED")
        rev_before = self.reg.get_checkpoint("KETTLE-01").revision

        restored = self.reg.rollback_rule_version("KETTLE-01", "v1")
        self.assertEqual(restored.version_id, "v1")
        self.assertEqual(restored.status, "ACTIVE")
        self.assertEqual(self.reg.get_rule_version("v2").status, "ROLLED_BACK")
        cp_after = self.reg.get_checkpoint("KETTLE-01")
        self.assertEqual(cp_after.version_id, "v1")
        self.assertEqual(cp_after.revision, rev_before + 1)

    def test_retract_commit_and_quarantine_persistence(self) -> None:
        commit = BatchCommitRecord(
            "KETTLE-01:LOT-RET:v1", "LOT-RET", "KETTLE-01", "v1",
            "digest-ret", Decimal("93.80"), Decimal("1.90"), 8,
        )
        self.reg.record_batch_commit(commit)
        retracted = self.reg.retract_batch_commit("KETTLE-01", "LOT-RET")
        self.assertIsNotNone(retracted)
        assert retracted is not None
        self.assertEqual(retracted.state, "RETRACTED")
        self.assertEqual(len(self.reg.list_active_commits("KETTLE-01")), 0)

        q = QuarantineShardRecord(
            "KETTLE-01:LOT-RET:CH-D4", "LOT-RET", "KETTLE-01", "CH-D4", "v1",
            "SEVERE_ANHYDRITE_OVERBURN", Decimal("6.50"), Decimal("0"),
        )
        self.reg.record_quarantine_shard(q)
        listed = self.reg.list_quarantines("KETTLE-01", "LOT-RET")
        self.assertEqual(len(listed), 1)
        self.assertEqual(listed[0].chamber_id, "CH-D4")

    def test_unknown_kettle_or_version_raises_not_found(self) -> None:
        with self.assertRaises(VersionNotFoundError):
            self.reg.get_active_rule("KETTLE-UNKNOWN")
        with self.assertRaises(VersionNotFoundError):
            self.reg.rollback_rule_version("KETTLE-01", "v999")


if __name__ == "__main__":
    unittest.main()
