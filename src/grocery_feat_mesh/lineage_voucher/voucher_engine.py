"""Deterministic lineage voucher hashing and cross-module version consistency verification."""

from __future__ import annotations

import hashlib
import json
from collections import Counter
from typing import Any, Iterable, Mapping

from grocery_feat_mesh.contract_catalog.contracts import FeatureContractVersion
from grocery_feat_mesh.lineage_voucher.contracts import (
    LineageVoucher,
    ReconciliationAnomaly,
    ReconciliationReport,
)
from grocery_feat_mesh.timeout_cushion.contracts import CushionState


def compute_voucher_digest(
    captain_id: str,
    contract_id: str,
    schema_version: str,
    schema_fingerprint: str,
    transform_digest: str,
    cache_status: str,
    serving_mode: str,
    fallback_reason: str,
    top_skus: Iterable[str],
    reference_stats_digest: str = "",
    region: str = "",
    candidate_set_fingerprint: str = "",
) -> str:
    payload = {
        "captain_id": captain_id,
        "contract_id": contract_id,
        "schema_version": schema_version,
        "schema_fingerprint": schema_fingerprint,
        "transform_digest": transform_digest,
        "reference_stats_digest": reference_stats_digest,
        "region": region,
        "candidate_set_fingerprint": candidate_set_fingerprint,
        "cache_status": cache_status,
        "serving_mode": serving_mode,
        "fallback_reason": fallback_reason,
        "top_skus": list(top_skus),
    }
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()[:32]


def verify_voucher_integrity(voucher: LineageVoucher) -> bool:
    expected = compute_voucher_digest(
        captain_id=voucher.captain_id,
        contract_id=voucher.contract_id,
        schema_version=voucher.schema_version,
        schema_fingerprint=voucher.schema_fingerprint,
        transform_digest=voucher.transform_digest,
        cache_status=voucher.cache_status,
        serving_mode=voucher.serving_mode,
        fallback_reason=voucher.fallback_reason,
        top_skus=voucher.top_skus,
        reference_stats_digest=voucher.reference_stats_digest,
        region=voucher.region,
        candidate_set_fingerprint=voucher.candidate_set_fingerprint,
    )
    return expected == voucher.voucher_digest


def reconcile_mesh_state(
    active_contract: FeatureContractVersion,
    cushion_state: CushionState,
    vouchers: Iterable[LineageVoucher],
    cache_entries: Iterable[dict[str, Any]],
    known_contracts: Iterable[FeatureContractVersion] | None = None,
    active_reference_digests: Mapping[tuple[str, str], str] | None = None,
) -> ReconciliationReport:
    """Audit vouchers, active cache entries, contract versions, and reference digests for drift.

    Reference snapshots are scoped per (schema_version, region), so digest
    comparison uses that composite key rather than a single region-wide digest.
    """
    voucher_list = [v for v in vouchers if v.contract_id == active_contract.contract_id]
    cache_list = [c for c in cache_entries if c.get("contract_id") == active_contract.contract_id]

    known_fp_by_ver: dict[str, str] = {
        active_contract.schema_version: active_contract.schema_fingerprint
    }
    for item in known_contracts or ():
        if item.contract_id == active_contract.contract_id:
            known_fp_by_ver[item.schema_version] = item.schema_fingerprint

    reference_lookup = dict(active_reference_digests or {})
    anomalies: list[ReconciliationAnomaly] = []
    version_counts: Counter[str] = Counter()
    degraded_count = 0
    reference_drift_count = 0

    # Only the latest voucher per (captain, region) must anchor to the currently
    # active regional reference digest. Older vouchers are immutable historical
    # receipts of the digest that was active when they were issued.
    latest_voucher_key: dict[tuple[str, str], LineageVoucher] = {}
    for v in voucher_list:
        key = (v.captain_id, v.region)
        incumbent = latest_voucher_key.get(key)
        # Prefer the SQLite insertion sequence; fall back to timestamp/id for
        # callers that build vouchers outside the vault.
        v_order = v.insertion_rowid if v.insertion_rowid > 0 else 0
        i_order = incumbent.insertion_rowid if incumbent is not None and incumbent.insertion_rowid > 0 else 0
        if incumbent is None or v_order > i_order or (
            v_order == i_order
            and (v.created_at, v.voucher_id) >= (incumbent.created_at, incumbent.voucher_id)
        ):
            latest_voucher_key[key] = v
    latest_voucher_ids = {v.voucher_id for v in latest_voucher_key.values()}

    for v in voucher_list:
        version_counts[v.schema_version] += 1
        if v.serving_mode == "static_fallback":
            degraded_count += 1
            if not v.fallback_reason:
                anomalies.append(
                    ReconciliationAnomaly(
                        code="UNEXPLAINED_FALLBACK",
                        severity="high",
                        subject_id=v.voucher_id,
                        detail="Degraded voucher missing fallback_reason",
                    )
                )
        if not verify_voucher_integrity(v):
            anomalies.append(
                ReconciliationAnomaly(
                    code="DIGEST_TAMPERED",
                    severity="critical",
                    subject_id=v.voucher_id,
                    detail="Lineage voucher SHA-256 digest mismatch",
                )
            )
        expected_fp = known_fp_by_ver.get(v.schema_version)
        if expected_fp is None:
            anomalies.append(
                ReconciliationAnomaly(
                    code="UNKNOWN_SCHEMA_VERSION",
                    severity="high",
                    subject_id=v.voucher_id,
                    detail=f"Voucher references unregistered schema_version '{v.schema_version}'",
                )
            )
        elif expected_fp != v.schema_fingerprint:
            anomalies.append(
                ReconciliationAnomaly(
                    code="SCHEMA_FINGERPRINT_DRIFT",
                    severity="critical",
                    subject_id=v.voucher_id,
                    detail=f"Voucher fingerprint {v.schema_fingerprint} != registered {expected_fp}",
                )
            )
        # Reference digest drift only fails reconciliation for the most recent
        # serving receipt; superseded historical receipts remain valid evidence.
        if v.voucher_id in latest_voucher_ids:
            active_ref = reference_lookup.get((v.schema_version, v.region))
            if active_ref is not None and v.reference_stats_digest != active_ref:
                reference_drift_count += 1
                anomalies.append(
                    ReconciliationAnomaly(
                        code="REFERENCE_STATS_DRIFT",
                        severity="high",
                        subject_id=v.voucher_id,
                        detail=(
                            f"Latest voucher reference digest "
                            f"{v.reference_stats_digest or '<empty>'} != active digest "
                            f"{active_ref} for '{v.schema_version}'/'{v.region}'"
                        ),
                )
            )

    stale_reference_entries = 0
    for entry in cache_list:
        if entry.get("invalidated"):
            continue
        if (
            entry.get("schema_version") != active_contract.schema_version
            or entry.get("schema_fingerprint") != active_contract.schema_fingerprint
        ):
            anomalies.append(
                ReconciliationAnomaly(
                    code="STALE_ACTIVE_CACHE_ENTRY",
                    severity="medium",
                    subject_id=str(entry.get("cache_key", "")),
                    detail=(
                        f"Non-invalidated cache entry holds {entry.get('schema_version')} "
                        f"while active contract is {active_contract.schema_version}"
                    ),
                )
            )
        active_ref = reference_lookup.get(
            (str(entry.get("schema_version", "")), str(entry.get("region", "")))
        )
        if (
            active_ref is not None
            and str(entry.get("reference_stats_digest", "")) != active_ref
        ):
            stale_reference_entries += 1
            anomalies.append(
                ReconciliationAnomaly(
                    code="STALE_REFERENCE_CACHE_ENTRY",
                    severity="high",
                    subject_id=str(entry.get("cache_key", "")),
                    detail=(
                        f"Non-invalidated cache entry reference digest "
                        f"{entry.get('reference_stats_digest', '') or '<empty>'} "
                        f"!= active digest {active_ref}"
                    ),
                )
            )

    primary_digest = reference_lookup.get(
        (active_contract.schema_version, "east_china"),
        next(iter(reference_lookup.values()), ""),
    )
    return ReconciliationReport(
        contract_id=active_contract.contract_id,
        active_schema_version=active_contract.schema_version,
        active_schema_fingerprint=active_contract.schema_fingerprint,
        cushion_mode=cushion_state.mode,
        total_vouchers_checked=len(voucher_list),
        total_cache_entries_checked=len(cache_list),
        consistent=not anomalies,
        degraded_voucher_count=degraded_count,
        active_reference_stats_digest=primary_digest,
        reference_drift_voucher_count=reference_drift_count,
        stale_reference_cache_entry_count=stale_reference_entries,
        version_distribution=dict(sorted(version_counts.items())),
        anomalies=tuple(anomalies),
    )
