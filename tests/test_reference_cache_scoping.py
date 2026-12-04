"""Unit tests for candidate-pool and region scoped cache keys plus reference-digest staleness.

Covers the anti-naive traps where a cache key built only from the captain/contract
moment would return another candidate pool's dirty snapshot, and where a changed
persisted reference-stats summary must invalidate previously cached matrices.
"""

from __future__ import annotations

import unittest

from grocery_feat_mesh.contract_catalog import FeatureContractVersion, FeatureFieldSpec
from grocery_feat_mesh.core import MeshVault
from grocery_feat_mesh.staleness_guard import CachePolicy, StalenessGuardService
from grocery_feat_mesh.staleness_guard.cache_guard import build_slot_cache_key
from grocery_feat_mesh.transform_migrator import (
    TransformConfig,
    TransformMigratorService,
    WelfordStats,
)


class TestCandidatePoolRegionCacheScoping(unittest.TestCase):
    def setUp(self) -> None:
        self.vault = MeshVault(":memory:")
        self.guard = StalenessGuardService(self.vault, CachePolicy(ttl_seconds=300))
        self.migrator = TransformMigratorService(self.vault)
        self.contract = FeatureContractVersion(
            contract_id="captain_core",
            schema_version="v1",
            effective_from="2026-01-01T00:00:00Z",
            effective_to="2026-06-01T00:00:00Z",
            fields=(FeatureFieldSpec("repurchase_rate_7d", "float", True, 0.0),),
            schema_fingerprint="fp_v1_aaa",
        )
        self.as_of = "2026-03-20T00:00:00Z"
        self.cfg = TransformConfig(source_version="v1", target_version="v1")
        self.td = self.migrator.compute_config_digest(self.cfg)

    def tearDown(self) -> None:
        self.vault.close()

    def _bundle(self, value: float = 0.4):
        return self.migrator.migrate_raw_mappings(
            "CAP-1",
            [("SKU-1", {"repurchase_rate_7d": value})],
            self.contract,
            config=self.cfg,
        )

    def test_cache_key_includes_candidate_pool_and_region(self) -> None:
        base = build_slot_cache_key("CAP-1", "captain_core", self.as_of)
        pool_a = self.migrator.compute_candidate_fingerprint(["SKU-1", "SKU-2"])
        pool_b = self.migrator.compute_candidate_fingerprint(["SKU-1", "SKU-3"])
        key_a = build_slot_cache_key("CAP-1", "captain_core", self.as_of, pool_a, "east_china")
        key_b = build_slot_cache_key("CAP-1", "captain_core", self.as_of, pool_b, "east_china")
        key_other_region = build_slot_cache_key(
            "CAP-1", "captain_core", self.as_of, pool_a, "southwest"
        )
        self.assertNotEqual(base, key_a)
        self.assertNotEqual(key_a, key_b)
        self.assertNotEqual(key_a, key_other_region)

    def test_pool_swap_never_returns_dirty_snapshot_trap_61(self) -> None:
        """TRAP-61: same captain/contract moment but a changed candidate pool must miss, not hit."""
        pool_a = self.migrator.compute_candidate_fingerprint(["SKU-1", "SKU-2"])
        pool_b = self.migrator.compute_candidate_fingerprint(["SKU-1"])  # one SKU out of stock

        first = self.guard.get_or_recompute_matrix(
            "CAP-1", self.contract, self.td, self.as_of,
            lambda: self._bundle(), now_epoch=1000.0,
            candidate_set_fingerprint=pool_a, region="east_china",
        )
        second = self.guard.get_or_recompute_matrix(
            "CAP-1", self.contract, self.td, self.as_of,
            lambda: self._bundle(0.6), now_epoch=1010.0,
            candidate_set_fingerprint=pool_b, region="east_china",
        )
        self.assertEqual(first.cache_status, "CACHE_MISS_RECOMPUTED")
        # A distinct slot means the second request cannot observe pool A's rows.
        self.assertNotEqual(first.cache_key, second.cache_key)
        self.assertEqual(second.cache_status, "CACHE_MISS_RECOMPUTED")
        self.assertEqual(second.freshness.status_code, "CACHE_MISS")

    def test_same_pool_within_ttl_still_hits(self) -> None:
        pool = self.migrator.compute_candidate_fingerprint(["SKU-1", "SKU-2"])
        self.guard.get_or_recompute_matrix(
            "CAP-1", self.contract, self.td, self.as_of,
            lambda: self._bundle(), now_epoch=1000.0,
            candidate_set_fingerprint=pool, region="east_china",
        )
        hit = self.guard.get_or_recompute_matrix(
            "CAP-1", self.contract, self.td, self.as_of,
            lambda: self._bundle(), now_epoch=1010.0,
            candidate_set_fingerprint=pool, region="east_china",
        )
        self.assertEqual(hit.cache_status, "CACHE_HIT")
        self.assertFalse(hit.recomputed)

    def test_region_change_is_rejected_as_stale_trap_62(self) -> None:
        """TRAP-62: regional reference statistics must be isolated in separate cache slots."""
        pool = self.migrator.compute_candidate_fingerprint(["SKU-1"])
        self.guard.get_or_recompute_matrix(
            "CAP-1", self.contract, self.td, self.as_of,
            lambda: self._bundle(), now_epoch=1000.0,
            candidate_set_fingerprint=pool, region="east_china",
        )
        # Manually place a row under the same logical request but another region key
        # is impossible via key collision; instead verify freshness flags region drift.
        other = self.guard.inspect_snapshot_freshness(
            "CAP-1", self.contract, self.td, self.as_of, now_epoch=1005.0,
            candidate_set_fingerprint=pool, region="southwest",
        )
        self.assertEqual(other.status_code, "CACHE_MISS")

    def test_reference_digest_change_rejects_stale_cache_trap_63(self) -> None:
        """TRAP-63: a new reference-stats summary digest forces recompute of cached matrices."""
        pool = self.migrator.compute_candidate_fingerprint(["SKU-1"])
        ref_v1 = "refdigest-v1"
        self.guard.get_or_recompute_matrix(
            "CAP-1", self.contract, self.td, self.as_of,
            lambda: self._bundle(), now_epoch=1000.0,
            candidate_set_fingerprint=pool, region="east_china",
            reference_stats_digest=ref_v1,
        )
        stale = self.guard.inspect_snapshot_freshness(
            "CAP-1", self.contract, self.td, self.as_of, now_epoch=1005.0,
            candidate_set_fingerprint=pool, region="east_china",
            reference_stats_digest="refdigest-v2",
        )
        self.assertFalse(stale.is_fresh)
        self.assertEqual(stale.status_code, "STALE_REFERENCE_STATS")

    def test_reference_registry_versioning_and_idempotent_republish(self) -> None:
        stats = {
            "repurchase_rate_7d": WelfordStats(
                field_name="repurchase_rate_7d", count=3, mean=0.2,
                variance=0.01, std=0.1, zero_variance_guarded=False,
            )
        }
        v1 = self.migrator.register_reference_stats(self.contract, "east_china", stats, sample_size=3)
        self.assertEqual(v1["stats_version"], 1)
        # Identical summary republish must be idempotent (no new version, no cache churn).
        again = self.migrator.register_reference_stats(self.contract, "east_china", stats, sample_size=3)
        self.assertEqual(again["stats_version"], 1)
        self.assertEqual(again["stats_digest"], v1["stats_digest"])

        changed = {
            "repurchase_rate_7d": WelfordStats(
                field_name="repurchase_rate_7d", count=3, mean=0.35,
                variance=0.01, std=0.1, zero_variance_guarded=False,
            )
        }
        v2 = self.migrator.register_reference_stats(self.contract, "east_china", changed, sample_size=3)
        self.assertEqual(v2["stats_version"], 2)
        self.assertNotEqual(v2["stats_digest"], v1["stats_digest"])

    def test_reference_registry_isolated_per_region_and_version(self) -> None:
        stats = {
            "repurchase_rate_7d": WelfordStats(
                field_name="repurchase_rate_7d", count=2, mean=0.2,
                variance=0.01, std=0.1, zero_variance_guarded=False,
            )
        }
        east = self.migrator.register_reference_stats(self.contract, "east_china", stats)
        southwest = self.migrator.register_reference_stats(self.contract, "southwest", stats)
        self.assertNotEqual(east["stats_digest"], southwest["stats_digest"])
        self.assertEqual(
            self.migrator.get_active_reference_stats(self.contract, "east_china")["stats_version"],
            1,
        )
        self.assertEqual(
            self.migrator.get_active_reference_stats(self.contract, "southwest")["stats_version"],
            1,
        )


if __name__ == "__main__":
    unittest.main()
