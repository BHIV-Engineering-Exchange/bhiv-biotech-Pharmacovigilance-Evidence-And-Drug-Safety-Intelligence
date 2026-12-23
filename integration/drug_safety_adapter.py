"""
BHIV BiotechSystem — Drug Safety Integration Adapter (Shravani boundary)
Hariom Upadhyay | Backend Architecture & Integration | EOD 20 November 2026

Provides a safe read-only adapter for Shravani's drug safety import pipeline.
The staging deliverables are present in the Pharmacovigilance main branch under
integration_work/ following the merge of Shravani's PR #1.

DOCUMENTED BLOCKER:
  All 10 staged producer records fail receiver validation because source_url
  and required provenance fields are missing. This adapter surfaces the exact
  canonical validation issues and preserves the records for human review.

This adapter:
  - Reads Shravani's staged_receiver_records.json when the branch is locally present.
  - Does NOT copy Shravani's source code into this repository.
  - Does NOT resolve the provenance blocker — it documents it.
  - Preserves invalid records as-is for human review.

STATUS: REVIEWER SUMMARY IMPLEMENTATION — verify against the integration baseline.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple


# ---------------------------------------------------------------------------
# Service boundary status
# ---------------------------------------------------------------------------

DRUG_SAFETY_BRANCH_AVAILABLE = False
_drug_safety_staged_path: Optional[Path] = None

# Integration work is on the drug-safety-evidence-integration branch.
# After merge, files will be in integration_work/ subdirectory.
_candidate_paths = [
    Path(__file__).resolve().parent.parent / "integration_work" / "staged_receiver_records.json",
    Path(__file__).resolve().parent.parent / "integration_work" / "drug_safety_input.json",
]

for _p in _candidate_paths:
    if _p.exists():
        _drug_safety_staged_path = _p
        DRUG_SAFETY_BRANCH_AVAILABLE = True
        break


# ---------------------------------------------------------------------------
# Internal validation inspection helper
# ---------------------------------------------------------------------------

def _extract_candidate_validation_errors(rec: Dict[str, Any]) -> Tuple[bool, List[str]]:
    """
    Determine validation status and exact missing-field errors for a staged record.

    Uses the backend's canonical ``src.evidence_schema.validate_evidence``
    implementation. In that schema, ``adverse_event`` is optional; source_url
    and the four provenance fields are required. Missing values are reported
    without inventing replacements.
    """
    candidate = rec.get("receiver_candidate") if isinstance(rec.get("receiver_candidate"), dict) else rec
    if not isinstance(candidate, dict):
        return False, ["Invalid staged record: receiver candidate must be an object"]

    from src.evidence_schema import EvidenceRecord, validate_evidence

    record_fields = set(EvidenceRecord.__dataclass_fields__)
    payload = {key: value for key, value in candidate.items() if key in record_fields}
    payload.setdefault("adverse_event", None)
    try:
        evidence_record = EvidenceRecord(**payload)
    except TypeError as exc:
        return False, [f"Invalid or missing EvidenceRecord field: {exc}"]

    return validate_evidence(evidence_record)


def _is_sample_producer_record(record: Dict[str, Any]) -> bool:
    """Return True when original producer metadata marks the record as SAMPLE."""
    producer_record = record.get("original_producer_record") if isinstance(record, dict) else None
    producer_provenance = (
        producer_record.get("evidence_provenance")
        if isinstance(producer_record, dict) else None
    )
    return (
        isinstance(producer_provenance, dict)
        and producer_provenance.get("source_version") == "existing_test1_csv"
    )


def _build_reviewer_summary(record: Dict[str, Any], validation_errors: List[str]) -> Dict[str, Any]:
    """Summarize a failed record without inferring events or authenticating sources."""
    candidate = record.get("receiver_candidate")
    if not isinstance(candidate, dict):
        candidate = record

    is_sample = _is_sample_producer_record(record)

    adverse_event = candidate.get("adverse_event")
    if isinstance(adverse_event, str) and adverse_event.strip():
        event_summary = f"Adverse event recorded in the receiver fields: {adverse_event.strip()}."
    else:
        event_summary = "No adverse event was explicitly recorded in the receiver fields."

    issues = "; ".join(str(error) for error in validation_errors)
    return {
        "schema_version": "1.0.0",
        "method": "rule_based",
        "source_record_id": candidate.get("source_record_id"),
        "data_origin": "SAMPLE" if is_sample else "UNKNOWN",
        "summary": (
            f"{event_summary} Human review is required because receiver validation failed. "
            f"Reported issues: {issues}."
        ),
    }


# ---------------------------------------------------------------------------
# Public interface
# ---------------------------------------------------------------------------

def get_staged_records() -> Dict[str, Any]:
    """
    Load staged receiver records from Shravani's integration work.

    Returns a structured result with:
      - records: list of staged records (may be empty)
      - failed_validation: list of records that failed receiver validation
      - status: "AVAILABLE" | "NOT_AVAILABLE"
      - blocker: explanation when not available
    """
    staged_path = _drug_safety_staged_path
    if not DRUG_SAFETY_BRANCH_AVAILABLE or staged_path is None:
        return {
            "status": "NOT_AVAILABLE",
            "records": [],
            "failed_validation_count": 0,
            "failed_validation_records": [],
            "blocker": (
                "Shravani's integration_work/ staging files are not present in this working tree. "
                "PR #1 is merged, but the staged inputs are not available at the expected paths. "
                "KNOWN BLOCKER: The 10-record staging package previously lacked source_url "
                "and required provenance fields. No values are fabricated by this adapter."
            ),
            "dependency_pr": (
                "https://github.com/BHIV-Engineering-Exchange/"
                "bhiv-biotech-Pharmacovigilance-Evidence-And-Drug-Safety-Intelligence/pull/1"
            ),
        }

    try:
        with open(staged_path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
    except (json.JSONDecodeError, OSError) as exc:
        return {
            "status": "ERROR",
            "records": [],
            "failed_validation_count": 0,
            "failed_validation_records": [],
            "blocker": f"Could not read staged records: {exc}",
        }

    records = data if isinstance(data, list) else data.get("records", [])
    valid_records = []
    invalid_records = []

    for rec in records:
        if not isinstance(rec, dict):
            continue
        is_valid, validation_errors = _extract_candidate_validation_errors(rec)
        if is_valid:
            valid_records.append(rec)
        else:
            invalid_records.append({
                "record": rec,
                "validation_errors": validation_errors,
                "human_review_required": True,
                "disposition": "PRESERVED_FOR_REVIEW",
                "reviewer_summary": _build_reviewer_summary(rec, validation_errors),
            })

    return {
        "status": "AVAILABLE",
        "records": valid_records,
        "failed_validation_count": len(invalid_records),
        "failed_validation_records": invalid_records,
        "blocker": (
            f"{len(invalid_records)} records failed receiver validation "
            f"(source_url and provenance fields missing). "
            f"Preserved for human review. Not automatically resolved."
        ) if invalid_records else None,
        "source_file": str(staged_path),
    }


def get_drug_safety_status() -> Dict[str, Any]:
    """Return the current Drug Safety integration status."""
    staged = get_staged_records()
    return {
        "available": DRUG_SAFETY_BRANCH_AVAILABLE,
        "staged_file": str(_drug_safety_staged_path) if _drug_safety_staged_path else None,
        "dependency_repo": (
            "https://github.com/BHIV-Engineering-Exchange/"
            "bhiv-biotech-Pharmacovigilance-Evidence-And-Drug-Safety-Intelligence"
        ),
        "dependency_branch": "main (integration_work staging deliverables)",
        "dependency_pr": (
            "https://github.com/BHIV-Engineering-Exchange/"
            "bhiv-biotech-Pharmacovigilance-Evidence-And-Drug-Safety-Intelligence/pull/1"
        ),
        "status": "CONNECTED_WITH_KNOWN_BLOCKER" if DRUG_SAFETY_BRANCH_AVAILABLE else "BLOCKED",
        "record_count": len(staged.get("records", [])) + staged.get("failed_validation_count", 0),
        "failed_validation_count": staged.get("failed_validation_count", 0),
        "blocker": staged.get("blocker") or (
            "Staging records are available. Confirm source_url and required provenance "
            "fields before treating any record as valid or importing it permanently."
        ),
    }


def build_contract_from_drug_safety_record(
    staged_item: Dict[str, Any],
) -> Any:
    """
    Wrap a staged Drug Safety record into a SharedEvidenceContract.
    Missing source and provenance values remain missing; no placeholders are added.
    """
    from copy import deepcopy
    from integration.shared_evidence_contract import SharedEvidenceContract

    candidate = (
        staged_item.get("receiver_candidate")
        if isinstance(staged_item, dict) and isinstance(staged_item.get("receiver_candidate"), dict)
        else staged_item
    )
    if not isinstance(candidate, dict):
        raise TypeError("staged_item must be a dictionary or contain 'receiver_candidate'")

    is_valid, validation_errors = _extract_candidate_validation_errors(staged_item)
    provenance = candidate.get("provenance")
    if not isinstance(provenance, dict):
        provenance = {}
    else:
        provenance = deepcopy(provenance)

    is_sample = _is_sample_producer_record(staged_item)
    data_origin = "SAMPLE" if is_sample else (candidate.get("data_origin") or "")

    contract = SharedEvidenceContract(
        evidence_id=candidate.get("evidence_id") or "",
        source_record_id=candidate.get("source_record_id") or "",
        source=candidate.get("source") or "",
        source_url=candidate.get("source_url") or "",
        drug_name=candidate.get("drug_name") or "",
        drug_identifier=candidate.get("drug_identifier"),
        evidence_type=candidate.get("evidence_type") or "",
        event_date=candidate.get("event_date"),
        retrieved_at=candidate.get("retrieved_at") or "",
        schema_version=candidate.get("schema_version") or "",
        provenance=provenance,
        data_origin=data_origin,
        validation_status="VALID" if is_valid else "INVALID",
        duplicate_status="UNKNOWN",
        conflict_status="UNKNOWN",
        human_review_status="PENDING",
        adverse_event=candidate.get("adverse_event"),
        producer_record=deepcopy(staged_item),
        producer_validation_status="PASSED" if is_valid else "FAILED",
        qc_errors=validation_errors or None,
        entity_resolution_status=candidate.get("entity_resolution_status"),
        canonical_entity_name=candidate.get("canonical_entity_name"),
        association_type=candidate.get("association_type"),
        notes="Staged Drug Safety record preserved for review; missing provenance is not inferred.",
    )
    return contract


def validate_drug_safety_through_qc(staged_item: Dict[str, Any]) -> Dict[str, Any]:
    """
    Bridge a staged Drug Safety record through Shyamal's QC Engine.
    """
    from integration.qc_adapter import (
        build_qc_record_from_contract,
        validate_qc_record,
    )

    contract = build_contract_from_drug_safety_record(staged_item)
    qc_record = build_qc_record_from_contract(contract.to_dict())
    if _is_sample_producer_record(staged_item) or str(contract.data_origin).upper() == "SAMPLE":
        qc_record["synthetic_data_declaration"] = "SAMPLE / SYNTHETIC / FOR SOFTWARE TESTING"
    return validate_qc_record(qc_record)
