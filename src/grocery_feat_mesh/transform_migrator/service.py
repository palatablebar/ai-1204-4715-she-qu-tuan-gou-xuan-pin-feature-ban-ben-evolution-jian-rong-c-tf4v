"""Service interface for cross-version feature migration and Welford standardization."""

from __future__ import annotations

from typing import Iterable, Mapping

from grocery_feat_mesh.contract_catalog.contracts import FeatureContractVersion
from grocery_feat_mesh.core.mesh_vault import MeshVault, utc_now_iso
from grocery_feat_mesh.transform_migrator.contracts import (
    MigrationBundle,
    TransformConfig,
    WelfordStats,
)
from grocery_feat_mesh.transform_migrator.welford_engine import (
    compute_candidate_set_fingerprint,
    compute_reference_stats_digest,
    compute_transform_digest,
    migrate_and_standardize_cohort,
    welford_online_stats,
)
from grocery_feat_mesh.window_extractor.contracts import CaptainSkuWindowStats


def build_reference_stats_key(contract_id: str, schema_version: str, region: str) -> str:
    """Logical key scoping one versioned reference-stats series to contract + region."""
    return f"ref|{contract_id}|{schema_version}|{region}"


class TransformMigratorService:
    """Converts extracted PIT rows or raw mappings into contract-compliant scaled matrices."""

    def __init__(self, vault: MeshVault | None = None) -> None:
        self._vault = vault

    # ---- digest helpers ----

    def compute_config_digest(self, config: TransformConfig) -> str:
        return compute_transform_digest(config)

    def compute_reference_digest(
        self,
        stats_by_field: Mapping[str, WelfordStats],
        region: str = "",
    ) -> str:
        return compute_reference_stats_digest(stats_by_field, region=region)

    def compute_candidate_fingerprint(self, sku_ids: Iterable[str]) -> str:
        return compute_candidate_set_fingerprint(sku_ids)

    # ---- reference statistics fitting (pure, stateless) ----

    def fit_reference_stats(
        self,
        raw_rows: Iterable[Mapping[str, float | None]],
        field_names: Iterable[str],
        zero_variance_eps: float = 1e-12,
    ) -> dict[str, WelfordStats]:
        buffered = list(raw_rows)
        stats: dict[str, WelfordStats] = {}
        for name in field_names:
            values = [
                float(row[name])
                for row in buffered
                if name in row and row[name] is not None
            ]
            stats[name] = welford_online_stats(name, values, zero_variance_eps=zero_variance_eps)
        return stats

    # ---- persisted, versioned, region-aware reference statistics registry ----

    def register_reference_stats(
        self,
        contract: FeatureContractVersion,
        region: str,
        stats_by_field: Mapping[str, WelfordStats],
        sample_size: int = 0,
        source_note: str = "",
        stats_version: int | None = None,
    ) -> dict[str, object]:
        """Persist a new immutable versioned reference-stats snapshot for a region.

        Version numbers are monotonic per (contract, schema, region) series. A
        changed snapshot yields a new digest, which drives cache invalidation and
        lineage reconciliation.
        """
        if self._vault is None:
            raise RuntimeError("TransformMigratorService requires a MeshVault to persist reference stats")
        stats_key = build_reference_stats_key(
            contract.contract_id, contract.schema_version, region
        )
        digest = compute_reference_stats_digest(stats_by_field, region=region)
        current = self._vault.fetch_latest_reference_stats(stats_key)
        # Idempotent: an unchanged summary must not mint a new version or churn
        # caches. Only an actually changed digest advances the version number.
        if current is not None and str(current["stats_digest"]) == digest and stats_version is None:
            return current
        next_version = (
            int(stats_version)
            if stats_version is not None
            else (int(current["stats_version"]) + 1 if current is not None else 1)
        )
        record = {
            "stats_key": stats_key,
            "contract_id": contract.contract_id,
            "schema_version": contract.schema_version,
            "region": region,
            "stats_version": next_version,
            "stats_digest": digest,
            "sample_size": int(sample_size),
            "source_note": source_note,
            "stats": {k: v.to_dict() for k, v in sorted(stats_by_field.items())},
            "created_at": utc_now_iso(),
        }
        self._vault.put_reference_stats_version(record)
        return self._vault.fetch_reference_stats_version(stats_key, next_version)  # type: ignore[return-value]

    def get_active_reference_stats(
        self,
        contract: FeatureContractVersion,
        region: str,
    ) -> dict[str, object] | None:
        if self._vault is None:
            return None
        stats_key = build_reference_stats_key(
            contract.contract_id, contract.schema_version, region
        )
        return self._vault.fetch_latest_reference_stats(stats_key)

    @staticmethod
    def reference_stats_from_record(
        record: Mapping[str, object],
    ) -> dict[str, WelfordStats]:
        stats: dict[str, WelfordStats] = {}
        for name, raw in (record["stats"] or {}).items():  # type: ignore[union-attr]
            stats[str(name)] = WelfordStats(
                field_name=str(raw["field_name"]),
                count=int(raw["count"]),
                mean=float(raw["mean"]),
                variance=float(raw["variance"]),
                std=float(raw["std"]),
                zero_variance_guarded=bool(raw["zero_variance_guarded"]),
            )
        return stats

    def ensure_region_reference_stats(
        self,
        contract: FeatureContractVersion,
        region: str,
        raw_rows: Iterable[Mapping[str, float | None]],
        source_note: str = "region_baseline_bootstrap",
    ) -> dict[str, object]:
        """Return the active regional snapshot, fitting and persisting v1 on first use.

        Region-specific snapshots let standardization track local unit-price / GMV
        differences instead of forcing one global fixed reference, while remaining
        stable across individual candidate-pool changes.
        """
        existing = self.get_active_reference_stats(contract, region)
        if existing is not None:
            return existing
        buffered = list(raw_rows)
        stats = self.fit_reference_stats(buffered, contract.field_names())
        return self.register_reference_stats(
            contract=contract,
            region=region,
            stats_by_field=stats,
            sample_size=len(buffered),
            source_note=source_note,
        )

    # ---- cohort migration ----

    def migrate_window_rows(
        self,
        captain_id: str,
        window_rows: Iterable[CaptainSkuWindowStats],
        contract: FeatureContractVersion,
        config: TransformConfig | None = None,
        reference_stats: Mapping[str, WelfordStats] | None = None,
        reference_stats_digest: str = "",
        reference_stats_version: int = 0,
    ) -> MigrationBundle:
        active_cfg = config or TransformConfig(
            source_version=contract.schema_version,
            target_version=contract.schema_version,
        )
        sku_raw = [(row.sku_id, row.to_raw_feature_map()) for row in window_rows]
        return migrate_and_standardize_cohort(
            captain_id=captain_id,
            sku_raw_rows=sku_raw,
            contract=contract,
            config=active_cfg,
            reference_stats=reference_stats,
            reference_stats_digest=reference_stats_digest,
            reference_stats_version=reference_stats_version,
        )

    def migrate_raw_mappings(
        self,
        captain_id: str,
        sku_raw_rows: list[tuple[str, Mapping[str, float | None]]],
        contract: FeatureContractVersion,
        config: TransformConfig | None = None,
        reference_stats: Mapping[str, WelfordStats] | None = None,
        reference_stats_digest: str = "",
        reference_stats_version: int = 0,
    ) -> MigrationBundle:
        active_cfg = config or TransformConfig(
            source_version=contract.schema_version,
            target_version=contract.schema_version,
        )
        return migrate_and_standardize_cohort(
            captain_id=captain_id,
            sku_raw_rows=sku_raw_rows,
            contract=contract,
            config=active_cfg,
            reference_stats=reference_stats,
            reference_stats_digest=reference_stats_digest,
            reference_stats_version=reference_stats_version,
        )
