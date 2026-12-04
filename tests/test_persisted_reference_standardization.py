"""Unit tests for persisted-reference standardization stability (out-of-stock removal).

The naive approach recomputes mean/std inside each request's candidate cohort, so
removing one SKU shifts every survivor's z-score and reshuffles the whole board.
Anchoring scaling to an immutable persisted reference snapshot keeps survivor
scores bit-for-bit identical regardless of pool membership changes.
"""

from __future__ import annotations

import unittest

from grocery_feat_mesh.contract_catalog import FeatureContractVersion, FeatureFieldSpec
from grocery_feat_mesh.transform_migrator import TransformConfig, TransformMigratorService


class TestPersistedReferenceStandardization(unittest.TestCase):
    def setUp(self) -> None:
        self.migrator = TransformMigratorService()
        self.contract = FeatureContractVersion(
            contract_id="captain_core",
            schema_version="v1",
            effective_from="2026-01-01T00:00:00Z",
            effective_to="2026-06-01T00:00:00Z",
            fields=(
                FeatureFieldSpec("repurchase_rate_7d", "float", True, 0.0),
                FeatureFieldSpec("gmv_sum_30d", "float", True, 0.0),
            ),
            schema_fingerprint="fp_v1_ref",
        )
        self.cfg = TransformConfig(source_version="v1", target_version="v1")

    def _reference(self):
        # Fitted once over a stable superset pool, then frozen.
        return self.migrator.fit_reference_stats(
            [
                {"repurchase_rate_7d": 0.10, "gmv_sum_30d": 1000.0},
                {"repurchase_rate_7d": 0.20, "gmv_sum_30d": 2000.0},
                {"repurchase_rate_7d": 0.30, "gmv_sum_30d": 3000.0},
                {"repurchase_rate_7d": 0.40, "gmv_sum_30d": 4000.0},
            ],
            ["repurchase_rate_7d", "gmv_sum_30d"],
        )

    def test_inline_cohort_standardization_reshuffles_on_removal_naive_baseline(self) -> None:
        """Demonstrates the defect: without a persisted reference, removing one SKU moves z-scores."""
        full_rows = [
            ("SKU-A", {"repurchase_rate_7d": 0.10, "gmv_sum_30d": 1000.0}),
            ("SKU-B", {"repurchase_rate_7d": 0.20, "gmv_sum_30d": 2000.0}),
            ("SKU-C", {"repurchase_rate_7d": 0.30, "gmv_sum_30d": 3000.0}),
        ]
        shrunk_rows = full_rows[:-1]  # SKU-C goes out of stock
        full = self.migrator.migrate_raw_mappings(
            "CAP-1", full_rows, self.contract, config=self.cfg
        )
        shrunk = self.migrator.migrate_raw_mappings(
            "CAP-1", shrunk_rows, self.contract, config=self.cfg
        )
        full_z = {r.sku_id: r.scaled_features for r in full.rows}
        shrunk_z = {r.sku_id: r.scaled_features for r in shrunk.rows}
        # Naive in-cohort statistics change -> survivor z-scores drift.
        self.assertNotEqual(
            full_z["SKU-A"]["gmv_sum_30d"], shrunk_z["SKU-A"]["gmv_sum_30d"]
        )
        self.assertEqual(full.standardization_scope, "cohort_inline")

    def test_persisted_reference_keeps_survivor_zscores_identical_trap_64(self) -> None:
        """TRAP-64: removing an out-of-stock SKU leaves every survivor's scaled vector unchanged."""
        ref = self._reference()
        digest = self.migrator.compute_reference_digest(ref, region="east_china")
        full_rows = [
            ("SKU-A", {"repurchase_rate_7d": 0.10, "gmv_sum_30d": 1000.0}),
            ("SKU-B", {"repurchase_rate_7d": 0.20, "gmv_sum_30d": 2000.0}),
            ("SKU-C", {"repurchase_rate_7d": 0.30, "gmv_sum_30d": 3000.0}),
        ]
        shrunk_rows = full_rows[:-1]

        full = self.migrator.migrate_raw_mappings(
            "CAP-1", full_rows, self.contract, config=self.cfg,
            reference_stats=ref, reference_stats_digest=digest, reference_stats_version=1,
        )
        shrunk = self.migrator.migrate_raw_mappings(
            "CAP-1", shrunk_rows, self.contract, config=self.cfg,
            reference_stats=ref, reference_stats_digest=digest, reference_stats_version=1,
        )
        self.assertEqual(full.standardization_scope, "persisted_reference")
        self.assertEqual(full.reference_stats_digest, digest)
        full_z = {r.sku_id: r.scaled_features for r in full.rows}
        shrunk_z = {r.sku_id: r.scaled_features for r in shrunk.rows}
        for sku_id in ("SKU-A", "SKU-B"):
            self.assertEqual(full_z[sku_id], shrunk_z[sku_id])

    def test_survivor_ranking_unchanged_after_stockout_removal_trap_64(self) -> None:
        """TRAP-64 end behavior: relative ranking of surviving SKUs is stable on removal."""
        from grocery_feat_mesh.repurchase_rank.service import RepurchaseRankService

        ref = self._reference()
        digest = self.migrator.compute_reference_digest(ref, region="east_china")
        ranker = RepurchaseRankService()
        full_rows = [
            ("SKU-A", {"repurchase_rate_7d": 0.40, "gmv_sum_30d": 4000.0}),
            ("SKU-B", {"repurchase_rate_7d": 0.20, "gmv_sum_30d": 2000.0}),
            ("SKU-C", {"repurchase_rate_7d": 0.10, "gmv_sum_30d": 1000.0}),
        ]
        full_bundle = self.migrator.migrate_raw_mappings(
            "CAP-1", full_rows, self.contract, config=self.cfg,
            reference_stats=ref, reference_stats_digest=digest, reference_stats_version=1,
        )
        shrunk_bundle = self.migrator.migrate_raw_mappings(
            "CAP-1", full_rows[:-1], self.contract, config=self.cfg,
            reference_stats=ref, reference_stats_digest=digest, reference_stats_version=1,
        )
        full_rank = ranker.score_single(full_bundle, top_k=5).top_sku_ids()
        shrunk_rank = ranker.score_single(shrunk_bundle, top_k=5).top_sku_ids()
        survivors = [sku for sku in full_rank if sku in {"SKU-A", "SKU-B"}]
        self.assertEqual([sku for sku in shrunk_rank if sku in survivors], survivors)


if __name__ == "__main__":
    unittest.main()
