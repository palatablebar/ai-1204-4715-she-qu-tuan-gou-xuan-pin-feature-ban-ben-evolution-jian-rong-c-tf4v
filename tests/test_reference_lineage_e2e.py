"""End-to-end acceptance tests for pool/region-scoped caching and reference-stats lineage.

Exercises the real recommendation entry (FeatureMeshRuntime.recommend_captain),
the persisted versioned reference registry, cache invalidation on summary change,
and lineage voucher reconciliation over SQLite WAL.
"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from grocery_feat_mesh.cli import FeatureMeshRuntime
from grocery_feat_mesh.transform_migrator.contracts import WelfordStats


class TestReferenceLineageEndToEnd(unittest.TestCase):
    def setUp(self) -> None:
        self.runtime = FeatureMeshRuntime(db_path=":memory:")
        self.runtime.bootstrap_baseline()
        self.pool = sorted(
            m.sku_id
            for m in self.runtime.candidate_catalog.values()
            if m.region in ("east_china", "all")
        )
        self.contract = self.runtime.catalog.resolve_active_contract(
            "captain_selection_core", self.runtime.default_as_of
        )

    def tearDown(self) -> None:
        self.runtime.close()

    def test_recommendation_uses_persisted_reference_and_records_lineage(self) -> None:
        res = self.runtime.recommend_captain(
            "CAP-HZ-001", region="east_china", candidate_skus=self.pool, top_k=5
        )
        self.assertEqual(res["cache"]["standardization_scope"], "persisted_reference")
        self.assertTrue(res["cache"]["reference_stats_digest"])
        self.assertEqual(res["cache"]["region"], "east_china")
        self.assertTrue(res["cache"]["candidate_set_fingerprint"])
        # Voucher carries the same reference digest and an intact SHA-256 receipt.
        self.assertEqual(
            res["voucher"]["reference_stats_digest"],
            res["cache"]["reference_stats_digest"],
        )
        voucher = self.runtime.vouchers.list_vouchers()[0]
        self.assertTrue(self.runtime.vouchers.verify_voucher(voucher))

    def test_stockout_removal_keeps_survivor_board_stable_via_recommendation_entry(self) -> None:
        full = self.runtime.recommend_captain(
            "CAP-HZ-001", region="east_china", candidate_skus=self.pool,
            top_k=10, now_epoch=1000.0,
        )
        removed = self.pool[-1]
        shrunk_pool = self.pool[:-1]
        shrunk = self.runtime.recommend_captain(
            "CAP-HZ-001", region="east_china", candidate_skus=shrunk_pool,
            top_k=10, now_epoch=1010.0,
        )
        # Different pool -> different cache slot, never a dirty hit.
        self.assertNotEqual(full["cache"]["cache_key"], shrunk["cache"]["cache_key"])
        self.assertNotEqual(
            full["cache"]["candidate_set_fingerprint"],
            shrunk["cache"]["candidate_set_fingerprint"],
        )
        full_scores = {
            it["sku_id"]: (it["rank"], it["propensity_score"])
            for it in full["online_ranking"]["items"]
        }
        for it in shrunk["online_ranking"]["items"]:
            rank, score = full_scores[it["sku_id"]]
            self.assertEqual(it["propensity_score"], score)
            self.assertEqual(it["rank"], rank)
        shrunk_ids = [i["sku_id"] for i in shrunk["online_ranking"]["items"]]
        self.assertNotIn(removed, shrunk_ids)

    def test_reference_summary_change_invalidates_cache_and_recomputes_trap_63(self) -> None:
        first = self.runtime.recommend_captain(
            "CAP-HZ-001", region="east_china", candidate_skus=self.pool,
            top_k=5, now_epoch=2000.0,
        )
        hit = self.runtime.recommend_captain(
            "CAP-HZ-001", region="east_china", candidate_skus=self.pool,
            top_k=5, now_epoch=2010.0,
        )
        self.assertEqual(hit["cache"]["cache_status"], "CACHE_HIT")
        old_digest = first["cache"]["reference_stats_digest"]

        rec = self.runtime.migrator.get_active_reference_stats(self.contract, "east_china")
        stats = self.runtime.migrator.reference_stats_from_record(rec)
        drifted = {
            name: WelfordStats(
                field_name=s.field_name, count=s.count,
                mean=s.mean + (750.0 if name == "gmv_sum_30d" else 0.0),
                variance=s.variance, std=s.std,
                zero_variance_guarded=s.zero_variance_guarded,
            )
            for name, s in stats.items()
        }
        new_rec = self.runtime.migrator.register_reference_stats(
            self.contract, "east_china", drifted, sample_size=rec["sample_size"],
            source_note="regional_aov_drift",
        )
        self.assertNotEqual(new_rec["stats_digest"], old_digest)
        invalidated = self.runtime.staleness.invalidate_on_reference_change(old_digest)
        self.assertGreaterEqual(invalidated, 1)

        recomputed = self.runtime.recommend_captain(
            "CAP-HZ-001", region="east_china", candidate_skus=self.pool,
            top_k=5, now_epoch=2020.0,
        )
        self.assertTrue(recomputed["cache"]["recomputed"])
        self.assertEqual(
            recomputed["cache"]["reference_stats_digest"], new_rec["stats_digest"]
        )

    def test_audit_flags_historical_reference_drift_and_recovers_after_recompute(self) -> None:
        self.runtime.recommend_captain(
            "CAP-HZ-001", region="east_china", candidate_skus=self.pool,
            top_k=5, now_epoch=3000.0,
        )
        rec = self.runtime.migrator.get_active_reference_stats(self.contract, "east_china")
        stats = self.runtime.migrator.reference_stats_from_record(rec)
        drifted = {
            name: WelfordStats(
                field_name=s.field_name, count=s.count, mean=s.mean + 999.0,
                variance=s.variance, std=s.std,
                zero_variance_guarded=s.zero_variance_guarded,
            )
            for name, s in stats.items()
        }
        self.runtime.migrator.register_reference_stats(
            self.contract, "east_china", drifted, sample_size=rec["sample_size"],
            source_note="drift_audit_check",
        )
        # Before recompute, the old voucher is provably anchored to a stale digest.
        drift_audit = self.runtime.run_audit()
        self.assertGreaterEqual(
            drift_audit["reconciliation"]["reference_drift_voucher_count"], 1
        )
        codes = {a["code"] for a in drift_audit["reconciliation"]["anomalies"]}
        self.assertIn("REFERENCE_STATS_DRIFT", codes)

        # Recompute on the new active digest, then re-audit: no drift remains.
        self.runtime.staleness.invalidate_on_reference_change(rec["stats_digest"])
        self.runtime.recommend_captain(
            "CAP-HZ-001", region="east_china", candidate_skus=self.pool,
            top_k=5, now_epoch=3010.0,
        )
        clean_audit = self.runtime.run_audit()
        self.assertEqual(clean_audit["reconciliation"]["reference_drift_voucher_count"], 0)
        self.assertTrue(clean_audit["reconciliation"]["consistent"])

    def test_reference_registry_persists_across_sqlite_reopen(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            db_file = Path(tmpdir) / "ref_lineage.sqlite3"
            rt1 = FeatureMeshRuntime(db_path=db_file)
            try:
                rt1.bootstrap_baseline()
                res = rt1.recommend_captain(
                    "CAP-HZ-001", region="east_china", candidate_skus=self.pool, top_k=5
                )
                digest = res["cache"]["reference_stats_digest"]
            finally:
                rt1.close()

            rt2 = FeatureMeshRuntime(db_path=db_file)
            try:
                rt2.bootstrap_baseline()
                rec = rt2.migrator.get_active_reference_stats(self.contract, "east_china")
                self.assertIsNotNone(rec)
                self.assertEqual(rec["stats_digest"], digest)
                # Reopened runtime reuses the persisted snapshot -> cache hit path
                # anchors against the identical regional reference digest.
                again = rt2.recommend_captain(
                    "CAP-HZ-001", region="east_china", candidate_skus=self.pool, top_k=5
                )
                self.assertEqual(
                    again["cache"]["reference_stats_digest"], digest
                )
            finally:
                rt2.close()


if __name__ == "__main__":
    unittest.main()
