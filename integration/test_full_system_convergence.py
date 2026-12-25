"""
BHIV BiotechSystem — Full System Convergence & Component Integration Test Suite
Owner: Hariom Upadhyay | Backend Architecture & Integration / Technical Convergence

Tests all 5 key system components:
  1. QC Engine (Shyamal) — Verification & Draft 2020-12 Schema Validation
  2. Drug Safety & Biomedical Evidence (Shravani) — Staged record adapter, contract bridging & blocker transparency
  3. Drug Discovery (Shamit) — Candidate record loading, score reproducibility gap analysis & QC bridging
  4. Patient Data & Clinical Intake — PII sanitization, contract normalization, QC validation & audit persistence
  5. Backend REST API Endpoints — In-process TestClient and live socket verification
"""

from __future__ import annotations

import copy
import json
import socket
import sys
import threading
import time
from pathlib import Path
from typing import Any, Dict, List
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

# Ensure root is in sys.path
_ROOT = Path(__file__).resolve().parent.parent
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from integration.shared_evidence_contract import (
    CONTRACT_VERSION,
    SharedEvidenceContract,
    from_evidence_record,
)
from integration.qc_adapter import (
    QC_ENGINE_AVAILABLE,
    build_qc_record_from_contract,
    get_qc_engine_status,
    validate_qc_record,
)
from integration.drug_safety_adapter import (
    get_drug_safety_status,
    get_staged_records,
    build_contract_from_drug_safety_record,
    validate_drug_safety_through_qc,
)
from integration.drug_discovery_adapter import (
    find_candidate_records_file,
    get_drug_discovery_status,
    load_candidate_records,
    inspect_candidate_record,
    build_contract_from_candidate,
    validate_candidate_through_qc,
    REQUIRED_SCORE_FIELDS,
)
from integration.patient_data_adapter import (
    get_patient_data_status,
    process_patient_intake,
    sanitize_patient_identifier,
    validate_patient_intake_payload,
)
from integration.api_service import app
from src.evidence_store import load_evidence


# ---------------------------------------------------------------------------
# Test Suite 1: QC Engine Component Integration
# ---------------------------------------------------------------------------

class TestQCEngineComponent:
    def test_qc_engine_is_installed_as_package(self):
        """QC Engine must be importable as an installed package, not a stub."""
        import qc_engine.engine as qe
        assert qe.ENGINE_VERSION == "1.0.0"
        assert qe.SCHEMA_VERSION == "1.0.0"
        assert QC_ENGINE_AVAILABLE is True

    def test_qc_engine_status_is_verified(self):
        """get_qc_engine_status must report VERIFIED with no blocker."""
        status = get_qc_engine_status()
        assert status["available"] is True
        assert status["status"] == "VERIFIED"
        assert status["blocker"] is None

    def test_qc_validation_runs_live_draft_2020_12_schema(self):
        """Live QC validation correctly accepts valid record and rejects invalid."""
        valid_rec = {
            "schema_version": "1.0.0",
            "evidence_id": "EV-TEST-QC-001",
            "study_id": "STUDY-QC-001",
            "source": "Analytical Assay",
            "protocol_reference": "NOT_REPORTED",
            "sample_identification": "NOT_REPORTED",
            "control_identification": "NOT_REPORTED",
            "experimental_conditions": "NOT_REPORTED",
            "measurement_method": "HPLC-UV",
            "method_validation_status": "VALIDATED",
            "raw_data_availability": "AVAILABLE",
            "missing_data": [],
            "deviations": [],
            "statistical_reporting": "NOT_REPORTED",
            "reproducibility": "NOT_REPORTED",
            "limitations": "NOT_REPORTED",
            "evidence_category": "Analytical",
            "synthetic_data_declaration": "SAMPLE / SYNTHETIC / FOR SOFTWARE TESTING",
            "reviewer_status": "NOT REVIEWED",
            "evidence_quality": "VERIFIED",
            "final_review_status": "READY FOR HUMAN REVIEW",
        }
        res = validate_qc_record(valid_rec)
        assert res["qc_status"] == "PASS"
        assert res["qc_errors"] == []

        bad_rec = copy.deepcopy(valid_rec)
        del bad_rec["evidence_category"]
        res_bad = validate_qc_record(bad_rec)
        assert res_bad["qc_status"] == "FAIL"
        assert len(res_bad["qc_errors"]) > 0


# ---------------------------------------------------------------------------
# Test Suite 2: Drug Safety & Biomedical Evidence Component
# ---------------------------------------------------------------------------

class TestDrugSafetyComponent:
    def test_drug_safety_status_reports_accurate_blockers(self):
        """Drug safety status correctly surfaces staged files and known provenance blocker."""
        status = get_drug_safety_status()
        assert status["available"] is True
        assert "staged_file" in status
        assert status["record_count"] == 10
        assert status["failed_validation_count"] == 10
        assert "provenance" in status["blocker"].lower() or "source_url" in status["blocker"].lower()

    def test_staged_records_loaded_and_preserved(self):
        """Staged records are preserved verbatim without altering failing records."""
        staged = get_staged_records()
        assert staged["status"] == "AVAILABLE"
        assert staged["failed_validation_count"] == 10
        first_fail = staged["failed_validation_records"][0]
        assert first_fail["disposition"] == "PRESERVED_FOR_REVIEW"
        assert first_fail["human_review_required"] is True

    def test_drug_safety_contract_bridging(self):
        """Drug safety staged records bridge to SharedEvidenceContract without fabricating missing source_url."""
        staged = get_staged_records()
        raw_item = staged["failed_validation_records"][0]["record"]
        contract = build_contract_from_drug_safety_record(raw_item)
        assert contract.evidence_type == "Adverse Event Report"
        assert contract.validation_status == "INVALID"
        assert contract.human_review_status == "PENDING"
        assert contract.source_record_id == "EV001"

    def test_drug_safety_qc_validation_bridge(self):
        """Drug safety record bridges into Shyamal's QC Engine."""
        staged = get_staged_records()
        raw_item = staged["failed_validation_records"][0]["record"]
        qc_result = validate_drug_safety_through_qc(raw_item)
        assert qc_result["engine_available"] is True
        assert qc_result["qc_status"] == "FAIL"


# ---------------------------------------------------------------------------
# Test Suite 3: Drug Discovery Component
# ---------------------------------------------------------------------------

class TestDrugDiscoveryComponent:
    def test_candidate_dataset_override_and_portable_fallback(self, tmp_path, monkeypatch):
        fallback = tmp_path / "candidate_records_with_provenance.json"
        fallback.write_text("[]", encoding="utf-8")
        configured = tmp_path / "configured.json"
        configured.write_text("[]", encoding="utf-8")
        monkeypatch.setattr("integration.drug_discovery_adapter._CANDIDATE_SEARCH_PATHS", [fallback])

        monkeypatch.setenv("DRUG_DISCOVERY_DATA_PATH", str(configured))
        assert find_candidate_records_file() == configured

        monkeypatch.setenv("DRUG_DISCOVERY_DATA_PATH", str(tmp_path / "missing.json"))
        assert find_candidate_records_file() is None
        assert "DRUG_DISCOVERY_DATA_PATH" in get_drug_discovery_status()["blocker"]

        monkeypatch.delenv("DRUG_DISCOVERY_DATA_PATH")
        assert find_candidate_records_file() == fallback

    def test_drug_discovery_status_and_records_available(self):
        """Candidate records exist and status reports CONNECTED_WITH_LIMITATIONS."""
        status = get_drug_discovery_status()
        assert status["available"] is True
        assert status["record_count"] == 10
        assert status["incomplete_score_input_count"] == 10
        assert "score.score_inputs" in status["blocker"]

    def test_candidate_inspection_detects_missing_score_inputs(self):
        """Inspection of committed records catches missing score_inputs without fabricating scores."""
        candidates = load_candidate_records()
        assert len(candidates) == 10
        c1 = candidates[0]
        inspection = inspect_candidate_record(c1)
        assert inspection["candidate_id"] == "C-001"
        assert inspection["compound_name"] == "Rifampicin"
        assert inspection["score_inputs_present"] is False
        assert inspection["score_reproducible"] is False
        assert len(inspection["missing_score_fields"]) == len(REQUIRED_SCORE_FIELDS)
        assert inspection["total_score"] is None
        assert inspection["score_status"] == "INCOMPLETE"
        assert inspection["human_review_required"] is True

    def test_candidate_inspection_with_valid_score_inputs(self):
        """When valid score inputs are present, score is deterministically calculated."""
        synthetic_candidate = {
            "candidate_id": "C-SYNTH-099",
            "compound_name": "TestCompound",
            "score": {
                "score_inputs": {f: 4 for f in REQUIRED_SCORE_FIELDS}
            }
        }
        inspection = inspect_candidate_record(synthetic_candidate)
        assert inspection["score_reproducible"] is True
        assert inspection["total_score"] == 32
        assert inspection["score_status"] == "COMPLETE"

    def test_candidate_contract_bridging(self):
        """Candidate record wraps into SharedEvidenceContract cleanly."""
        candidates = load_candidate_records()
        contract = build_contract_from_candidate(candidates[0])
        assert contract.evidence_type == "Drug discovery candidate record"
        assert contract.drug_name == "Rifampicin"
        assert contract.human_review_status == "PENDING"
        assert contract.validation_status == "REVIEW_REQUIRED"

    def test_candidate_qc_validation_bridge(self):
        """A missing source URL prevents a source-verified QC result."""
        candidates = load_candidate_records()
        qc_result = validate_candidate_through_qc(candidates[0])
        assert qc_result["engine_available"] is True
        assert qc_result["qc_status"] == "FAIL"
        assert "source_url" in qc_result["source_gaps"]
        assert "retrieved_at" in qc_result["source_gaps"]

    def test_candidate_contract_preserves_supplied_provenance_and_reports_missing_source(self):
        candidate = {
            "candidate_id": "TEST-1",
            "provenance": {"source_system": "fixture", "retrieval_method": " ", "transformation": 1},
        }
        original = copy.deepcopy(candidate)
        contract = build_contract_from_candidate(candidate)

        assert candidate == original
        assert contract.provenance == original["provenance"]
        assert contract.source_url == ""
        assert contract.retrieved_at == ""
        assert contract.validation_status == "REVIEW_REQUIRED"
        assert inspect_candidate_record(candidate)["source_gaps"] == [
            "source_url", "retrieved_at", "provenance.underlying_dataset",
            "provenance.retrieval_method", "provenance.transformation",
        ]

    @pytest.mark.parametrize("origin", [{}, {"data_origin": "unrecognized"}])
    def test_candidate_with_unverified_origin_cannot_be_source_verified(self, origin):
        candidate = {
            "candidate_id": "TEST-2",
            "source_url": "https://pubchem.ncbi.nlm.nih.gov/compound/135398739",
            "retrieved_at": "2026-12-24T00:00:00Z",
            "provenance": dict.fromkeys(
                ("source_system", "underlying_dataset", "retrieval_method", "transformation"),
                "fixture",
            ),
            "score": {"score_inputs": dict.fromkeys(REQUIRED_SCORE_FIELDS, 1)},
            **origin,
        }
        assert inspect_candidate_record(candidate)["source_gaps"] == []
        contract = build_contract_from_candidate(candidate)
        assert contract.data_origin == "UNKNOWN"
        assert contract.validation_status == "REVIEW_REQUIRED"
        qc_result = validate_candidate_through_qc(candidate)
        assert qc_result["qc_status"] == "FAIL"
        assert any("synthetic_data_declaration" in error for error in qc_result["qc_errors"])

    @pytest.mark.parametrize("bad_origin", [None, "", "UNKNOWN", "UNSUPPORTED"])
    def test_map_synthetic_declaration_rejects_unverified_origins(self, bad_origin):
        from integration.qc_adapter import map_synthetic_declaration
        from integration.shared_evidence_contract import from_evidence_record

        assert map_synthetic_declaration(bad_origin, "EV-DISC-1") == ""
        assert map_synthetic_declaration("REAL_WORLD", "EV-DISC-1") == "REAL / SOURCE-VERIFIED"
        assert map_synthetic_declaration("SYNTHETIC", "EV-DISC-1") == "SAMPLE / SYNTHETIC / FOR SOFTWARE TESTING"

        rec = {
            "evidence_id": "EV-DISC-1",
            "source_record_id": "C-001",
            "source": "DrugDiscovery",
            "source_url": "https://example.org/record",
            "drug_name": "Rifampicin",
            "evidence_type": "Drug discovery candidate record",
            "retrieved_at": "2026-12-24T00:00:00Z",
            "schema_version": "1.0.0",
            "provenance": {"source_system": "DrugDiscovery"},
        }
        if bad_origin is not None:
            rec["data_origin"] = bad_origin
        contract = from_evidence_record(rec)
        expected_origin = bad_origin if bad_origin else "UNKNOWN"
        assert contract.data_origin == expected_origin
        is_valid, errors = contract.validate()
        assert is_valid is False
        assert any("data_origin" in err for err in errors)

    @pytest.mark.parametrize("valid_url", [
        "https://pubchem.ncbi.nlm.nih.gov/compound/135398739",
        "http://clinicaltrials.gov/study/NCT00000001",
        "https://münchen.de/research",
    ])
    def test_valid_external_source_urls_accepted(self, valid_url):
        candidate = {
            "candidate_id": "TEST-URL-OK",
            "data_origin": "REAL_WORLD",
            "source_url": valid_url,
            "retrieved_at": "2026-12-24T00:00:00Z",
            "provenance": dict.fromkeys(
                ("source_system", "underlying_dataset", "retrieval_method", "transformation"),
                "verified_source",
            ),
            "score": {"score_inputs": dict.fromkeys(REQUIRED_SCORE_FIELDS, 1)},
        }
        inspection = inspect_candidate_record(candidate)
        assert inspection["source_gaps"] == []
        contract = build_contract_from_candidate(candidate)
        assert contract.validation_status == "VALID"

    @pytest.mark.parametrize("bad_url", [
        None,
        "",
        "   ",
        "not-a-url",
        "https:///missing-host",
        "https://bad host.org/record",
        "https://pubchem.ncbi.nlm.nih.gov:badport/x",
        "file:///etc/passwd",
        "ftp://ftp.ncbi.nlm.nih.gov/file",
        "javascript:alert(1)",
        "http://localhost:8000/candidates",
        "http://127.0.0.1/candidates",
        "https://10.0.0.5/candidates",
        "https://bad..host/path",
        "https://-invalid.example.edu/path",
        "https://invalid-.example.edu/path",
        "https://public.example.edu../path",
        "https://224.0.0.1/path",
        "https://100.64.0.1/path",
        "https://[ff02::1]/path",
        "https://bhiv.local/drug-discovery/candidates/C-001",
        "https://service.internal/record",
        "https://example.invalid/fixture",
        "https://example.com/record",
        "https://example\u3002com/record",
        "https://example\uff0ecom/record",
        "https://example\uff61com/record",
        "https://sub\u3002example\u3002org/a/b",
        "https://api\uff0ebhiv\uff0elocal/drug",
        "https://foo\uff61example\uff61invalid/path",
        "https://public.example.edu\u3002\u3002/path",
        "https://sub.example.org/record",
        "https://fixture.test/record",
    ])
    def test_invalid_or_placeholder_source_urls_rejected(self, bad_url):
        candidate = {
            "candidate_id": "TEST-URL-BAD",
            "data_origin": "REAL_WORLD",
            "source_url": bad_url,
            "retrieved_at": "2026-12-24T00:00:00Z",
            "provenance": dict.fromkeys(
                ("source_system", "underlying_dataset", "retrieval_method", "transformation"),
                "verified_source",
            ),
            "score": {"score_inputs": dict.fromkeys(REQUIRED_SCORE_FIELDS, 1)},
        }
        inspection = inspect_candidate_record(candidate)
        assert "source_url" in inspection["source_gaps"]
        contract = build_contract_from_candidate(candidate)
        assert contract.validation_status == "REVIEW_REQUIRED"
        qc_result = validate_candidate_through_qc(candidate)
        assert qc_result["qc_status"] == "FAIL"
        assert "source_url" in qc_result["source_gaps"]
        assert any("synthetic_data_declaration" in err for err in qc_result["qc_errors"])


# ---------------------------------------------------------------------------
# Test Suite 4: Patient Data & Clinical Intake Component
# ---------------------------------------------------------------------------

class TestPatientDataComponent:
    def test_patient_identifier_sanitization_and_pseudonymization(self):
        """Patient MRN/ID is pseudonymized via deterministic SHA-256 and never stored in plain text."""
        raw_mrn = "MRN-987654321"
        pseudo1 = sanitize_patient_identifier(raw_mrn)
        pseudo2 = sanitize_patient_identifier(raw_mrn)
        assert pseudo1 == pseudo2
        assert raw_mrn not in pseudo1
        assert pseudo1.startswith("PT-")

    def test_intake_validation_rejects_forbidden_pii(self):
        """Payloads containing explicit forbidden PII fields are rejected."""
        bad_payload = {
            "report_id": "RPT-PII-001",
            "drug_name": "ASPIRIN",
            "ssn": "000-11-2222",
        }
        valid, errors = validate_patient_intake_payload(bad_payload)
        assert valid is False
        assert any("Direct PII fields are strictly forbidden" in e for e in errors)

    def test_process_patient_intake_end_to_end(self, tmp_path, monkeypatch):
        """Patient observation intake creates contract, runs QC, and persists with audit."""
        import src.evidence_store as src_evidence_store

        isolated_store = tmp_path / "evidence_output.json"
        monkeypatch.setattr(src_evidence_store, "EVIDENCE_FILE", str(isolated_store))

        payload = {
            "report_id": "PT-RPT-001",
            "drug_name": "Lisinopril",
            "patient_id": "HOSPITAL-PT-555",
            "adverse_event": "Persistent Dry Cough",
            "reporter_role": "ATTENDING_PHYSICIAN",
            "data_origin": "REAL_WORLD",
        }
        res = process_patient_intake(payload, store_evidence=True)
        assert res["status"] == "ACCEPTED"
        assert res["report_id"] == "PT-RPT-001"
        assert res["pseudonymized_patient_id"].startswith("PT-")
        assert res["qc_status"] == "PASS"
        assert res["stored"] is True
        assert isolated_store.exists()
        assert res["human_review_required"] is True
        assert res["contract"]["adverse_event"] == "Persistent Dry Cough"


# ---------------------------------------------------------------------------
# Test Suite 5: Extended FastAPI Endpoints
# ---------------------------------------------------------------------------

class TestExtendedAPIEndpoints:
    @pytest.fixture
    def client(self):
        return TestClient(app)

    def test_health_reports_all_five_components(self, client):
        """GET /health reports status for all integrated components."""
        res = client.get("/health")
        assert res.status_code == 200
        data = res.json()
        assert data["status"] == "OK"
        integrations = data["integrations"]
        assert integrations["qc_engine_shyamal"] == "VERIFIED"
        assert integrations["drug_safety_shravani"] in ("CONNECTED_WITH_KNOWN_BLOCKER", "BLOCKED")
        assert integrations["drug_discovery_shamit"] in ("CONNECTED_WITH_LIMITATIONS", "PROPOSED")
        assert integrations["patient_data"] == "AVAILABLE"
        assert integrations["fastapi"] == "AVAILABLE"

    def test_patient_intake_endpoint(self, client):
        """POST /api/v1/patient/intake ingests, pseudonymizes, and validates clinical observations."""
        payload = {
            "report_id": "API-PT-001",
            "drug_name": "Metformin",
            "patient_id": "PT-MRN-444",
            "adverse_event": "Lactic Acidosis Suspicion",
            "data_origin": "REAL_WORLD",
            "store_evidence": False,
        }
        res = client.post("/api/v1/patient/intake", json=payload)
        assert res.status_code == 200
        data = res.json()
        assert data["status"] == "ACCEPTED"
        assert data["report_id"] == "API-PT-001"
        assert data["qc_status"] == "PASS"
        assert "PT-MRN-444" not in data["pseudonymized_patient_id"]

    def test_drug_safety_staged_endpoint(self, client):
        """GET /api/v1/drug-safety/staged exposes staged records and known blocker details."""
        res = client.get("/api/v1/drug-safety/staged")
        assert res.status_code == 200
        data = res.json()
        assert data["status"] == "AVAILABLE"
        assert data["failed_validation_count"] == 10
        assert data["blocker"] is not None

    def test_discovery_candidates_endpoint(self, client):
        """GET /api/v1/discovery/candidates exposes candidate compound gap analysis."""
        res = client.get("/api/v1/discovery/candidates")
        assert res.status_code == 200
        data = res.json()
        assert data["record_count"] == 10
        assert data["incomplete_score_count"] == 10
        assert len(data["candidates"]) == 10
        c1 = data["candidates"][0]
        assert c1["compound_name"] == "Rifampicin"
        assert c1["score_status"] == "INCOMPLETE"

    def test_discovery_validate_candidate_endpoint(self, client):
        """POST /api/v1/discovery/validate-candidate rejects incomplete candidate as unverified."""
        candidates = load_candidate_records()
        res = client.post("/api/v1/discovery/validate-candidate", json=candidates[0])
        assert res.status_code == 200
        data = res.json()
        assert data["engine_available"] is True
        assert data["qc_status"] == "FAIL"
        assert "source_url" in data["source_gaps"]
        assert "retrieved_at" in data["source_gaps"]
        assert any("synthetic_data_declaration" in err for err in data["qc_errors"])

    def test_services_status_includes_all_components(self, client):
        """GET /api/v1/services/status includes all components with accurate diagnostic details."""
        res = client.get("/api/v1/services/status")
        assert res.status_code == 200
        services = res.json()["services"]
        assert "QCEngine_Shyamal" in services
        assert "DrugSafety_Shravani" in services
        assert "DrugDiscovery_Shamit" in services
        assert "PatientData_ClinicalIntake" in services
        assert services["QCEngine_Shyamal"]["status"] == "VERIFIED"
        assert services["PatientData_ClinicalIntake"]["status"] == "AVAILABLE"
