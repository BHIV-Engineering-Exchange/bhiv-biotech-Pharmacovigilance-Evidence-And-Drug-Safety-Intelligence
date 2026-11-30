"""
BHIV BiotechSystem — Phase 4 Defect Closure Regression Tests
Covers:
  - BLK-NEW-01 (P0): Fail-closed PII rejection on POST /api/v1/patient/intake
  - BLK-NEW-02 (P1): Patient evidence storage return-type handling (added/duplicate/conflict/error)
  - CM-03 (P1): Drug Safety staged validation error surfacing
"""

from __future__ import annotations

import sys
from pathlib import Path
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

_ROOT = Path(__file__).resolve().parent.parent
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

import src.evidence_store as src_evidence_store
from integration.api_service import app
from integration.drug_safety_adapter import (
    build_contract_from_drug_safety_record,
    get_staged_records,
)
from integration.patient_data_adapter import process_patient_intake


@pytest.fixture
def client():
    return TestClient(app)


# ---------------------------------------------------------------------------
# BLK-NEW-01: Patient PII Rejection Regression Tests
# ---------------------------------------------------------------------------

@pytest.mark.parametrize(
    "pii_field,pii_value",
    [
        ("ssn", "000-11-2222"),
        ("passport", "SYN-PASS-999"),
        ("credit_card", "4111-1111-1111-1111"),
        ("full_name", "Synthetic Test Patient"),
        ("social_security_number", "000-22-3333"),
    ],
)
def test_patient_intake_api_rejects_forbidden_pii(client, pii_field, pii_value):
    """POST /api/v1/patient/intake must fail closed (422) on any forbidden PII key."""
    payload = {
        "report_id": f"SYN-PII-{pii_field}",
        "drug_name": "Aspirin",
        "data_origin": "SYNTHETIC",
        "store_evidence": False,
        pii_field: pii_value,
    }
    res = client.post("/api/v1/patient/intake", json=payload)
    assert res.status_code == 422, f"Expected 422 for {pii_field}, got {res.status_code}"
    assert "Direct PII fields are strictly forbidden" in res.text


def test_patient_intake_api_accepts_valid_synthetic_payload(client):
    """Valid synthetic patient intake payload continues to succeed after PII fix."""
    payload = {
        "report_id": "SYN-PT-VALID-P4",
        "drug_name": "Aspirin",
        "patient_id": "SYN-MRN-P4",
        "adverse_event": "Nausea",
        "data_origin": "SYNTHETIC",
        "store_evidence": False,
    }
    res = client.post("/api/v1/patient/intake", json=payload)
    assert res.status_code == 200
    data = res.json()
    assert data["status"] == "ACCEPTED"
    assert data["pseudonymized_patient_id"].startswith("PT-")
    assert data["qc_status"] == "PASS"
    assert data["human_review_required"] is True


# ---------------------------------------------------------------------------
# BLK-NEW-02: Patient Evidence Storage Regression Tests
# ---------------------------------------------------------------------------

def test_patient_intake_storage_added_duplicate_conflict(tmp_path, monkeypatch):
    """Verify stored=True on new insert, stored=False on duplicate & conflict."""
    store_file = tmp_path / "test_evidence_output.json"
    monkeypatch.setattr(src_evidence_store, "EVIDENCE_FILE", str(store_file))

    base_payload = {
        "report_id": "SYN-STORE-001",
        "drug_name": "Metformin",
        "patient_id": "SYN-MRN-STORE-1",
        "adverse_event": "Headache",
        "data_origin": "SYNTHETIC",
    }

    # 1. New record -> stored=True
    res1 = process_patient_intake(base_payload, store_evidence=True)
    assert res1["status"] == "ACCEPTED"
    assert res1["stored"] is True

    # 2. Exact duplicate -> stored=False
    res2 = process_patient_intake(base_payload, store_evidence=True)
    assert res2["status"] == "ACCEPTED"
    assert res2["stored"] is False

    # 3. Conflict (same report_id/source_record_id, different adverse_event) -> stored=False
    conflict_payload = dict(base_payload, adverse_event="Dizziness")
    res3 = process_patient_intake(conflict_payload, store_evidence=True)
    assert res3["status"] == "ACCEPTED"
    assert res3["stored"] is False


def test_patient_intake_storage_exception_returns_stored_false():
    """Storage exception must be caught safely and report stored=False."""
    payload = {
        "report_id": "SYN-STORE-ERR-001",
        "drug_name": "Ibuprofen",
        "patient_id": "SYN-MRN-ERR-1",
        "adverse_event": "Rash",
        "data_origin": "SYNTHETIC",
    }
    with patch("integration.patient_data_adapter.add_evidence_with_audit", side_effect=OSError("disk full")):
        res = process_patient_intake(payload, store_evidence=True)
    assert res["status"] == "ACCEPTED"
    assert res["stored"] is False


# ---------------------------------------------------------------------------
# CM-03: Drug Safety Missing-Field Error Surfacing Regression Tests
# ---------------------------------------------------------------------------

def test_drug_safety_staged_surfaces_exact_missing_fields():
    """get_staged_records must surface exact missing source_url, provenance, and adverse_event."""
    res = get_staged_records()
    assert res["status"] == "AVAILABLE"
    assert res["failed_validation_count"] == 10
    first_errors = res["failed_validation_records"][0]["validation_errors"]
    assert "Unknown validation failure" not in first_errors
    assert any("source_url" in e for e in first_errors)
    assert any("underlying_dataset" in e for e in first_errors)
    assert any("retrieval_method" in e for e in first_errors)
    assert any("transformation" in e for e in first_errors)
    assert any("adverse_event" in e for e in first_errors)


def test_drug_safety_contract_surfaces_missing_fields_and_preserves_explicit_rv():
    """build_contract_from_drug_safety_record surfaces missing fields and preserves receiver_validation."""
    staged = get_staged_records()
    raw_item = staged["failed_validation_records"][0]["record"]
    contract = build_contract_from_drug_safety_record(raw_item)
    assert contract.validation_status == "INVALID"
    assert contract.qc_errors is not None
    assert any("source_url" in e for e in contract.qc_errors)

    explicit_item = {
        "receiver_candidate": {
            "evidence_id": "EV-EXP-1",
            "drug_name": "Drug X",
            "source_url": "https://example.org/ev/1",
            "provenance": {
                "source_system": "FAERS",
                "underlying_dataset": "Q3",
                "retrieval_method": "API",
                "transformation": "V1",
            },
            "adverse_event": "Nausea",
        },
        "receiver_validation": {"valid": True, "errors": []},
    }
    valid_contract = build_contract_from_drug_safety_record(explicit_item)
    assert valid_contract.validation_status == "VALID"
    assert valid_contract.qc_errors is None
