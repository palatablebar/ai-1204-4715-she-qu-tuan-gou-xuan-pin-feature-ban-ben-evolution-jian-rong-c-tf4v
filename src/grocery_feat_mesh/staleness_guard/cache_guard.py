"""Cache key derivation and strict staleness detection for contract, pool, region, and transform evolution."""

from __future__ import annotations

import hashlib
from typing import Any

from grocery_feat_mesh.contract_catalog.contracts import FeatureContractVersion
from grocery_feat_mesh.staleness_guard.contracts import CachePolicy, SnapshotFreshnessResult


def build_slot_cache_key(
    captain_id: str,
    contract_id: str,
    as_of: str,
    candidate_set_fingerprint: str = "",
    region: str = "",
) -> str:
    """Deterministic logical slot key scoped to captain, contract moment, candidate pool, and region.

    Including the candidate-set fingerprint means swapping the candidate pool
    (including one SKU going out of stock) can never return another pool's dirty
    snapshot; the region segment keeps regional reference statistics isolated.
    """
    raw = (
        f"{captain_id}|{contract_id}|{as_of}|{region}|{candidate_set_fingerprint}".encode("utf-8")
    )
    return "slot_" + hashlib.sha256(raw).hexdigest()[:24]


def build_versioned_signature(
    contract: FeatureContractVersion,
    transform_digest: str,
    reference_stats_digest: str = "",
) -> str:
    raw = (
        f"{contract.contract_id}|{contract.schema_version}|{contract.schema_fingerprint}|"
        f"{transform_digest}|{reference_stats_digest}"
    ).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()[:24]


def evaluate_snapshot_freshness(
    cache_key: str,
    cached_entry: dict[str, Any] | None,
    expected_contract: FeatureContractVersion,
    expected_transform_digest: str,
    now_epoch: float,
    policy: CachePolicy,
    expected_reference_digest: str = "",
    expected_candidate_fingerprint: str = "",
    expected_region: str = "",
) -> SnapshotFreshnessResult:
    """Validate TTL, invalidation flag, contract version/fingerprint, transform digest,
    reference-stats digest, candidate-pool fingerprint, and region (TRAP-54)."""
    policy.validate()
    if cached_entry is None:
        return SnapshotFreshnessResult(
            cache_key=cache_key,
            is_fresh=False,
            status_code="CACHE_MISS",
            reason="no_cached_snapshot",
            age_seconds=0.0,
            expected_schema_version=expected_contract.schema_version,
            expected_transform_digest=expected_transform_digest,
            expected_reference_digest=expected_reference_digest,
            expected_candidate_fingerprint=expected_candidate_fingerprint,
            expected_region=expected_region,
        )

    age = max(0.0, round(now_epoch - float(cached_entry["created_epoch"]), 3))
    stored_version = str(cached_entry.get("schema_version", ""))
    stored_fp = str(cached_entry.get("schema_fingerprint", ""))
    stored_td = str(cached_entry.get("transform_digest", ""))
    stored_rd = str(cached_entry.get("reference_stats_digest", ""))
    stored_cf = str(cached_entry.get("candidate_set_fingerprint", ""))
    stored_region = str(cached_entry.get("region", ""))

    def _result(status: str, reason: str) -> SnapshotFreshnessResult:
        return SnapshotFreshnessResult(
            cache_key=cache_key,
            is_fresh=False,
            status_code=status,
            reason=reason,
            age_seconds=age,
            stored_schema_version=stored_version,
            expected_schema_version=expected_contract.schema_version,
            stored_transform_digest=stored_td,
            expected_transform_digest=expected_transform_digest,
            stored_reference_digest=stored_rd,
            expected_reference_digest=expected_reference_digest,
            stored_candidate_fingerprint=stored_cf,
            expected_candidate_fingerprint=expected_candidate_fingerprint,
            stored_region=stored_region,
            expected_region=expected_region,
        )

    if cached_entry.get("invalidated"):
        return _result("INVALIDATED", "explicitly_invalidated")

    if policy.reject_on_candidate_pool_change and stored_cf != expected_candidate_fingerprint:
        return _result(
            "STALE_CANDIDATE_POOL",
            f"candidate_set_fingerprint_mismatch:{stored_cf}!={expected_candidate_fingerprint}",
        )

    if stored_region != expected_region:
        return _result(
            "STALE_REGION",
            f"region_mismatch:{stored_region}!={expected_region}",
        )

    if policy.reject_on_contract_change:
        if stored_version != expected_contract.schema_version:
            return _result(
                "STALE_CONTRACT_VERSION",
                f"contract_version_mismatch:{stored_version}!={expected_contract.schema_version}",
            )
        if stored_fp != expected_contract.schema_fingerprint:
            return _result("STALE_SCHEMA_FINGERPRINT", "schema_fingerprint_mismatch")

    if policy.reject_on_transform_change and stored_td != expected_transform_digest:
        return _result(
            "STALE_TRANSFORM_DIGEST",
            f"transform_digest_mismatch:{stored_td}!={expected_transform_digest}",
        )

    if policy.reject_on_reference_change and stored_rd != expected_reference_digest:
        return _result(
            "STALE_REFERENCE_STATS",
            f"reference_stats_digest_mismatch:{stored_rd}!={expected_reference_digest}",
        )

    effective_ttl = min(policy.ttl_seconds, int(cached_entry.get("ttl_seconds", policy.ttl_seconds)))
    if age > effective_ttl:
        return _result("TTL_EXPIRED", f"age_{age}s_exceeds_ttl_{effective_ttl}s")

    return SnapshotFreshnessResult(
        cache_key=cache_key,
        is_fresh=True,
        status_code="FRESH_HIT",
        reason="matched_contract_transform_reference_pool_region_and_ttl",
        age_seconds=age,
        stored_schema_version=stored_version,
        expected_schema_version=expected_contract.schema_version,
        stored_transform_digest=stored_td,
        expected_transform_digest=expected_transform_digest,
        stored_reference_digest=stored_rd,
        expected_reference_digest=expected_reference_digest,
        stored_candidate_fingerprint=stored_cf,
        expected_candidate_fingerprint=expected_candidate_fingerprint,
        stored_region=stored_region,
        expected_region=expected_region,
    )
