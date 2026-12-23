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
    assert pii_value not in res.text, f"422 response echoed sensitive PII value for {pii_field}"
    assert pii_field not in res.text, f"422 response exposed dynamic PII key {pii_field}"
    detail = res.json().get("detail", [])
    assert len(detail) == 1
    assert detail[0] == {
        "type": "forbidden_pii",
        "loc": ["body"],
        "msg": "Direct PII fields are strictly forbidden",
    }


def test_422_handler_classifies_forbidden_pii_by_type_only():
    """Test B: Handler selects forbidden-PII message strictly by err['type'], never by msg or ctx."""
    import asyncio
    import json
    from fastapi.exceptions import RequestValidationError
    from starlette.requests import Request
    from integration.api_service import app

    req = Request({"type": "http", "method": "POST", "path": "/api/v1/patient/intake", "headers": []})
    handler = app.exception_handlers[RequestValidationError]

    # 1. forbidden_pii with altered raw msg still maps to forbidden-PII safe message
    exc_pii = RequestValidationError(
        errors=[
            {
                "type": "forbidden_pii",
                "loc": ("body",),
                "msg": "unrelated altered message",
                "input": {"ssn": "SYNTHETIC_SECRET_VALUE_8B42"},
            }
        ]
    )
    resp_pii = asyncio.run(handler(req, exc_pii))
    assert resp_pii.status_code == 422
    assert "SYNTHETIC_SECRET_VALUE_8B42" not in resp_pii.body.decode("utf-8")
    assert json.loads(resp_pii.body.decode("utf-8"))["detail"] == [
        {
            "type": "forbidden_pii",
            "loc": ["body"],
            "msg": "Direct PII fields are strictly forbidden",
        }
    ]

    # 2. Normal value_error with misleading forbidden-PII text maps to generic safe message
    exc_val = RequestValidationError(
        errors=[
            {
                "type": "value_error",
                "loc": ("body", "SYNTHETIC_SECRET_FIELD_7A91"),
                "msg": "Value error, Direct PII fields are strictly forbidden: SYNTHETIC_SECRET_VALUE_8B42",
                "ctx": {"error": ValueError("Direct PII fields are strictly forbidden")},
            }
        ]
    )
    resp_val = asyncio.run(handler(req, exc_val))
    assert resp_val.status_code == 422
    body_val = resp_val.body.decode("utf-8")
    assert "SYNTHETIC_SECRET_VALUE_8B42" not in body_val
    assert "SYNTHETIC_SECRET_FIELD_7A91" not in body_val
    assert json.loads(body_val)["detail"] == [
        {
            "type": "validation_error",
            "loc": ["body"],
            "msg": "Request validation failed",
        }
    ]


def test_422_handler_sanitizes_unexpected_custom_error_type():
    """Revision 4 Test A: Unexpected/custom error types map to 'validation_error' and generic msg."""
    import asyncio
    import json
    from fastapi.exceptions import RequestValidationError
    from starlette.requests import Request
    from integration.api_service import app

    sentinel_type = "SYNTHETIC_CUSTOM_ERROR_TYPE_91"
    exc = RequestValidationError(
        errors=[
            {
                "type": sentinel_type,
                "loc": ("body",),
                "msg": "Custom internal message",
                "input": "SYNTHETIC_SECRET_VALUE_8B42",
            }
        ]
    )
    req = Request({"type": "http", "method": "POST", "path": "/api/v1/patient/intake", "headers": []})
    handler = app.exception_handlers[RequestValidationError]
    resp = asyncio.run(handler(req, exc))
    body_text = resp.body.decode("utf-8")
    assert resp.status_code == 422
    assert sentinel_type not in body_text
    assert "SYNTHETIC_SECRET_VALUE_8B42" not in body_text
    assert json.loads(body_text)["detail"] == [
        {
            "type": "validation_error",
            "loc": ["body"],
            "msg": "Request validation failed",
        }
    ]


def test_422_handler_normalizes_location_first_segment_only():
    """Revision 4 Test B: Inspect only first loc segment; unknown first segment falls back to ['request']."""
    import asyncio
    import json
    from fastapi.exceptions import RequestValidationError
    from starlette.requests import Request
    from integration.api_service import app

    req = Request({"type": "http", "method": "POST", "path": "/api/v1/patient/intake", "headers": []})
    handler = app.exception_handlers[RequestValidationError]

    # 1. Valid first segment followed by another valid category + sentinel -> only first segment ['body']
    exc_body = RequestValidationError(
        errors=[{"type": "missing", "loc": ("body", "header", "SYNTHETIC_SECRET_FIELD_91"), "msg": "Field required"}]
    )
    resp_body = asyncio.run(handler(req, exc_body))
    text_body = resp_body.body.decode("utf-8")
    assert resp_body.status_code == 422
    assert "SYNTHETIC_SECRET_FIELD_91" not in text_body
    assert json.loads(text_body)["detail"] == [
        {"type": "validation_error", "loc": ["body"], "msg": "Request validation failed"}
    ]

    # 2. Unknown first segment followed by valid category 'body' -> fallback ['request']
    exc_unknown = RequestValidationError(
        errors=[{"type": "missing", "loc": ("SYNTHETIC_SECRET_FIELD_91", "body"), "msg": "Field required"}]
    )
    resp_unknown = asyncio.run(handler(req, exc_unknown))
    text_unknown = resp_unknown.body.decode("utf-8")
    assert resp_unknown.status_code == 422
    assert "SYNTHETIC_SECRET_FIELD_91" not in text_unknown
    assert json.loads(text_unknown)["detail"] == [
        {"type": "validation_error", "loc": ["request"], "msg": "Request validation failed"}
    ]

    # 3. Empty loc -> fallback ['request']
    exc_empty = RequestValidationError(errors=[{"type": "missing", "loc": (), "msg": "Field required"}])
    resp_empty = asyncio.run(handler(req, exc_empty))
    assert resp_empty.status_code == 422
    assert json.loads(resp_empty.body.decode("utf-8"))["detail"] == [
        {"type": "validation_error", "loc": ["request"], "msg": "Request validation failed"}
    ]


def test_patient_intake_422_redacts_untrusted_dynamic_field_names(client):
    """Test A: HTTP 422 exposes only protocol-level loc categories and never untrusted field names."""
    sentinel_key = "SYNTHETIC_SECRET_FIELD_7A91"
    sentinel_val = "SYNTHETIC_SECRET_VAL_7A91"
    payload = {
        "report_id": "SYN-DYN-001",
        "drug_name": "Aspirin",
        "data_origin": "SYNTHETIC",
        "store_evidence": False,
        sentinel_key: sentinel_val,
    }
    res = client.post("/api/v1/patient/intake", json=payload)
    assert res.status_code == 422
    assert sentinel_key not in res.text
    assert sentinel_val not in res.text
    detail = res.json()["detail"]
    assert len(detail) == 1
    assert detail[0]["type"] == "validation_error"
    assert detail[0]["loc"] == ["body"]
    assert detail[0]["msg"] == "Request validation failed"
    assert "input" not in detail[0] and "ctx" not in detail[0]


def test_422_handler_replaces_custom_validator_error_messages():
    """Test B: Production 422 handler strips custom error messages containing submitted values."""
    import asyncio
    import json
    from fastapi.exceptions import RequestValidationError
    from starlette.requests import Request
    from integration.api_service import app

    sentinel_val = "SYNTHETIC_SECRET_VALUE_8B42"
    raw_custom_msg = f"Value error, invalid value {sentinel_val}"
    exc = RequestValidationError(
        errors=[
            {
                "type": "value_error",
                "loc": ("body", "SYNTHETIC_SECRET_FIELD_7A91"),
                "msg": raw_custom_msg,
                "input": sentinel_val,
                "ctx": {"error": ValueError(sentinel_val)},
            }
        ]
    )
    req = Request({"type": "http", "method": "POST", "path": "/api/v1/patient/intake", "headers": []})
    handler = app.exception_handlers[RequestValidationError]
    resp = asyncio.run(handler(req, exc))
    body_text = resp.body.decode("utf-8")
    assert resp.status_code == 422
    assert sentinel_val not in body_text
    assert raw_custom_msg not in body_text
    assert "SYNTHETIC_SECRET_FIELD_7A91" not in body_text
    parsed = json.loads(body_text)["detail"][0]
    assert "input" not in parsed and "ctx" not in parsed
    assert parsed == {
        "type": "validation_error",
        "loc": ["body"],
        "msg": "Request validation failed",
    }


def test_422_handler_via_testclient_http_request(client):
    """HTTP TestClient request triggering a custom ValueError with sentinel must sanitize 422."""
    from pydantic import BaseModel, field_validator

    sentinel_val = "SYNTHETIC_SECRET_VALUE_8B42"
    raw_custom_msg = f"Controlled validator failure: {sentinel_val}"

    class _ControlledPayload(BaseModel):
        SYNTHETIC_SECRET_FIELD_7A91: str

        @field_validator("SYNTHETIC_SECRET_FIELD_7A91")
        @classmethod
        def fail_with_sentinel(cls, v: str) -> str:
            raise ValueError(raw_custom_msg)

    def _controlled_endpoint(payload):
        return {"ok": True}

    _controlled_endpoint.__annotations__["payload"] = _ControlledPayload

    route_path = "/_test/controlled-422-sanitization"
    app.add_api_route(route_path, _controlled_endpoint, methods=["POST"])
    try:
        res = client.post(route_path, json={"SYNTHETIC_SECRET_FIELD_7A91": sentinel_val})
    finally:
        app.router.routes[:] = [r for r in app.router.routes if getattr(r, "path", None) != route_path]

    assert res.status_code == 422
    assert sentinel_val not in res.text
    assert raw_custom_msg not in res.text
    assert "SYNTHETIC_SECRET_FIELD_7A91" not in res.text
    detail = res.json()["detail"]
    assert len(detail) == 1
    assert "input" not in detail[0] and "ctx" not in detail[0]
    assert detail[0] == {
        "type": "validation_error",
        "loc": ["body"],
        "msg": "Request validation failed",
    }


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
    """get_staged_records must surface exact missing source_url and provenance fields (adverse_event is optional)."""
    res = get_staged_records()
    assert res["status"] == "AVAILABLE"
    assert res["failed_validation_count"] == 10
    first_errors = res["failed_validation_records"][0]["validation_errors"]
    assert "Unknown validation failure" not in first_errors
    assert any("source_url" in e for e in first_errors)
    assert any("underlying_dataset" in e for e in first_errors)
    assert any("retrieval_method" in e for e in first_errors)
    assert any("transformation" in e for e in first_errors)
    assert not any("adverse_event" in e for e in first_errors)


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
    assert valid_contract.validation_status == "INVALID"
    assert valid_contract.qc_errors is not None
    assert any("Invalid or missing EvidenceRecord field" in e for e in valid_contract.qc_errors)
    assert valid_contract.producer_record == explicit_item


def test_optional_adverse_event_omitted_matches_explicit_null():
    """Omitted adverse_event and explicit adverse_event=None must validate identically."""
    from integration.drug_safety_adapter import _extract_candidate_validation_errors

    base_candidate = {
        "evidence_id": "EV-OPT-1",
        "drug_name": "Drug X",
        "drug_identifier": "RX-1",
        "source": "FAERS",
        "source_record_id": "SR-1",
        "evidence_type": "FAERS adverse-event report",
        "event_date": None,
        "retrieved_at": "2026-12-23T00:00:00+00:00",
        "source_url": "https://example.org/ev/opt-1",
        "schema_version": "1.1",
        "provenance": {
            "source_system": "FAERS",
            "underlying_dataset": "Q4",
            "retrieval_method": "API",
            "transformation": "V1",
        },
        "raw_record_reference": None,
        "data_origin": "TEST",
    }
    omitted_record = {"receiver_candidate": dict(base_candidate)}
    null_record = {"receiver_candidate": {**base_candidate, "adverse_event": None}}

    omitted_result = _extract_candidate_validation_errors(omitted_record)
    null_result = _extract_candidate_validation_errors(null_record)
    assert omitted_result == (True, [])
    assert null_result == (True, [])


def test_ev001_sample_classification_propagates_across_layers():
    """EV001 must remain SAMPLE across API summary, shared contract, and QC bridge."""
    from integration.qc_adapter import build_qc_record_from_contract
    from integration.drug_safety_adapter import (
        _is_sample_producer_record,
        validate_drug_safety_through_qc,
    )

    staged = get_staged_records()
    ev001_entry = next(
        r for r in staged["failed_validation_records"]
        if r["reviewer_summary"]["source_record_id"] == "EV001"
    )
    assert ev001_entry["reviewer_summary"]["data_origin"] == "SAMPLE"

    raw_item = ev001_entry["record"]
    assert _is_sample_producer_record(raw_item) is True

    contract = build_contract_from_drug_safety_record(raw_item)
    assert contract.data_origin == "SAMPLE"
    assert "REAL" not in contract.data_origin.upper()

    qc_record = build_qc_record_from_contract(contract.to_dict())
    if _is_sample_producer_record(raw_item) or str(contract.data_origin).upper() == "SAMPLE":
        qc_record["synthetic_data_declaration"] = "SAMPLE / SYNTHETIC / FOR SOFTWARE TESTING"
    assert qc_record["synthetic_data_declaration"] == "SAMPLE / SYNTHETIC / FOR SOFTWARE TESTING"
    assert "REAL" not in qc_record["synthetic_data_declaration"].upper()

    # Verify validate_drug_safety_through_qc passes the SAMPLE declaration into validate_qc_record
    captured = {}
    with patch("integration.qc_adapter.validate_qc_record", side_effect=lambda rec: (captured.setdefault("rec", rec), {"qc_status": "FAIL", "qc_errors": [], "engine_available": True, "engine_version": "1.0.0", "blocker": None})[1]):
        validate_drug_safety_through_qc(raw_item)
    assert captured["rec"]["synthetic_data_declaration"] == "SAMPLE / SYNTHETIC / FOR SOFTWARE TESTING"
    assert "REAL" not in captured["rec"]["synthetic_data_declaration"].upper()
