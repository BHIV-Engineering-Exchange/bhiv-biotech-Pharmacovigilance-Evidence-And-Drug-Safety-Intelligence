"""
BHIV BiotechSystem — Drug Discovery Ingestion & Evaluation Adapter
Hariom Upadhyay | Backend Architecture & Integration
Technical Convergence Baseline

Integrates Shamit's Drug Discovery candidate records (repo: bhiv-biotech-drug-discovery):
- Detects candidate dataset and provenance structure
- Validates presence/absence of score.score_inputs
- Never fabricates missing scientific scores, potency values, or rankings
- Flags input gaps deterministically and routes records for human review
- Bridges candidate records to SharedEvidenceContract and Shyamal's QC Engine
"""

from __future__ import annotations

import copy
import ipaddress
import json
import os
import re
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import urlsplit

from integration.shared_evidence_contract import (
    ALLOWED_DATA_ORIGINS,
    SharedEvidenceContract,
    from_evidence_record,
)
from integration.qc_adapter import (
    build_qc_record_from_contract,
    validate_qc_record,
)

# ---------------------------------------------------------------------------
# Known candidate score fields required by Shamit's scoring model (v2.0)
# ---------------------------------------------------------------------------

REQUIRED_SCORE_FIELDS = [
    "target_relevance",
    "mechanism_evidence",
    "potency_evidence",
    "selectivity_evidence",
    "adme_evidence",
    "safety_evidence",
    "research_development_evidence",
    "evidence_completeness",
]

MAX_SCORE_PER_DIMENSION = 5
MAX_TOTAL_SCORE = 40
_REQUIRED_PROVENANCE_FIELDS = ("source_system", "underlying_dataset", "retrieval_method", "transformation")

# Candidate search paths relative to the backend and sibling repositories.
_CANDIDATE_SEARCH_PATHS = [
    Path(__file__).resolve().parent.parent.parent / "bhiv-discovery" / "candidate_records_with_provenance.json",
    Path(__file__).resolve().parent.parent.parent / "bhiv-biotech-drug-discovery" / "candidate_records_with_provenance.json",
    Path(__file__).resolve().parent.parent.parent / "bhiv-biotech-drug-discovery" / "data" / "candidate_records_with_provenance.json",
    Path(__file__).resolve().parent.parent / "data" / "candidate_records_with_provenance.json",
]


def find_candidate_records_file() -> Optional[Path]:
    """Use the configured dataset, or look in standard locations if unset."""
    configured_path = os.getenv("DRUG_DISCOVERY_DATA_PATH", "").strip()
    if configured_path:
        target = Path(configured_path).expanduser()
        return target if target.is_file() else None

    for p in _CANDIDATE_SEARCH_PATHS:
        if p.is_file():
            return p
    return None


def get_drug_discovery_status() -> Dict[str, Any]:
    """
    Return the live status of the Drug Discovery integration boundary.
    """
    candidates_file = find_candidate_records_file()
    available = candidates_file is not None

    record_count = 0
    incomplete_count = 0
    if available and candidates_file:
        try:
            with open(candidates_file, "r", encoding="utf-8") as f:
                data = json.load(f)
                if isinstance(data, list):
                    record_count = len(data)
                    for r in data:
                        insp = inspect_candidate_record(r)
                        if not insp["score_reproducible"]:
                            incomplete_count += 1
        except Exception:
            pass

    return {
        "available": available,
        "source_file": str(candidates_file) if candidates_file else None,
        "dependency_repo": "https://github.com/BHIV-Engineering-Exchange/bhiv-biotech-drug-discovery",
        "status": "CONNECTED_WITH_LIMITATIONS" if available else "PROPOSED",
        "record_count": record_count,
        "incomplete_score_input_count": incomplete_count,
        "blocker": (
            "Candidate dataset unavailable. Check DRUG_DISCOVERY_DATA_PATH or the sibling repository."
            if not available
            else (
                f"{incomplete_count} of {record_count} candidate records "
                "lack complete 'score.score_inputs'. Scores remain incomplete and require human review."
                if incomplete_count > 0 else None
            )
        ),
    }


def load_candidate_records(path: Optional[Path] = None) -> List[Dict[str, Any]]:
    """
    Load raw candidate records from JSON file.
    """
    target = path or find_candidate_records_file()
    if not target or not target.is_file():
        return []

    try:
        with open(target, "r", encoding="utf-8") as f:
            data = json.load(f)
            return data if isinstance(data, list) else []
    except Exception:
        return []


_PLACEHOLDER_HOSTS = frozenset({
    "localhost",
    "example.com",
    "example.org",
    "example.net",
})
_PLACEHOLDER_SUFFIXES = (
    ".localhost",
    ".local",
    ".internal",
    ".invalid",
    ".test",
    ".example",
    ".example.com",
    ".example.org",
    ".example.net",
)


_IDNA_DOT_TRANSLATION = str.maketrans({
    "\u3002": ".",  # IDEOGRAPHIC FULL STOP (。)
    "\uff0e": ".",  # FULLWIDTH FULL STOP (．)
    "\uff61": ".",  # HALFWIDTH IDEOGRAPHIC FULL STOP (｡)
})


def _has_text(value: Any) -> bool:
    return isinstance(value, str) and bool(value.strip())


def _is_valid_source_url(value: Any) -> bool:
    """Return True only for absolute external HTTP(S) URLs (no placeholders/localhost/private IPs)."""
    if not isinstance(value, str):
        return False
    url = value.strip()
    if not url or any(ch.isspace() for ch in url):
        return False

    try:
        parts = urlsplit(url)
        # Access port to catch malformed port values (raises ValueError).
        _ = parts.port
    except ValueError:
        return False

    if parts.scheme.lower() not in ("http", "https"):
        return False

    raw_host = parts.hostname or ""
    # Normalize IDNA-equivalent Unicode full stops before stripping/checking placeholders.
    host = raw_host.translate(_IDNA_DOT_TRANSLATION).removesuffix(".").lower()
    if not host:
        return False

    try:
        ip = ipaddress.ip_address(host)
        return ip.is_global and not (ip.is_multicast or ip.is_reserved or getattr(ip, "is_site_local", False))
    except ValueError:
        try:
            domain = host.encode("idna").decode("ascii").lower()
        except UnicodeError:
            return False

        # Apply placeholder checks to the normalized lowercase ASCII hostname.
        if domain in _PLACEHOLDER_HOSTS or domain.endswith(_PLACEHOLDER_SUFFIXES):
            return False

        labels = domain.split(".")
        return (
            len(domain) <= 253
            and len(labels) >= 2
            and not labels[-1].isdigit()
            and all(re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", label) for label in labels)
        )


def inspect_candidate_record(record: Dict[str, Any]) -> Dict[str, Any]:
    """
    Inspect a candidate drug discovery record for score reproducibility and provenance.
    Strictly follows engineering boundary: no missing scores are invented.
    """
    if not isinstance(record, dict):
        return {
            "valid": False,
            "error": "Record must be a dictionary.",
            "score_reproducible": False,
            "human_review_required": True,
        }

    candidate_id = str(record.get("candidate_id") or "UNKNOWN_CANDIDATE")
    compound_name = str(record.get("compound_name") or "UNKNOWN_COMPOUND")

    score_obj = record.get("score")
    score_inputs = None
    if isinstance(score_obj, dict):
        score_inputs = score_obj.get("score_inputs")

    has_score_inputs = isinstance(score_inputs, dict) and bool(score_inputs)
    missing_score_fields = []
    normalized_inputs: Dict[str, Optional[int]] = {}

    if not has_score_inputs:
        missing_score_fields = list(REQUIRED_SCORE_FIELDS)
        for f in REQUIRED_SCORE_FIELDS:
            normalized_inputs[f] = None
    else:
        assert isinstance(score_inputs, dict)
        for f in REQUIRED_SCORE_FIELDS:
            val = score_inputs.get(f)
            if val is None or isinstance(val, bool):
                missing_score_fields.append(f)
                normalized_inputs[f] = None
            else:
                try:
                    s = int(val)
                    if 0 <= s <= MAX_SCORE_PER_DIMENSION:
                        normalized_inputs[f] = s
                    else:
                        missing_score_fields.append(f)
                        normalized_inputs[f] = None
                except (ValueError, TypeError):
                    missing_score_fields.append(f)
                    normalized_inputs[f] = None

    score_reproducible = has_score_inputs and (len(missing_score_fields) == 0)
    total_score = sum(v for v in normalized_inputs.values() if v is not None) if score_reproducible else None

    provenance = record.get("provenance")
    provenance_fields = provenance if isinstance(provenance, dict) else {}
    source_gaps: List[str] = []
    if not _is_valid_source_url(record.get("source_url")):
        source_gaps.append("source_url")
    if not _has_text(record.get("retrieved_at")):
        source_gaps.append("retrieved_at")
    source_gaps.extend(
        f"provenance.{field}" for field in _REQUIRED_PROVENANCE_FIELDS
        if not _has_text(provenance_fields.get(field))
    )
    origin = record.get("data_origin")
    if not isinstance(origin, str) or origin not in ALLOWED_DATA_ORIGINS:
        origin = "UNKNOWN"

    return {
        "candidate_id": candidate_id,
        "compound_name": compound_name,
        "source_database": record.get("source_database"),
        "molecular_identifier": record.get("molecular_identifier"),
        "target": record.get("target"),
        "mechanism_of_action": record.get("mechanism_of_action"),
        "therapeutic_area": record.get("therapeutic_area"),
        "evidence_stage": record.get("evidence_stage"),
        "has_provenance": bool(provenance_fields),
        "data_origin": origin,
        "source_gaps": source_gaps,
        "score_inputs_present": has_score_inputs,
        "missing_score_fields": missing_score_fields,
        "score_reproducible": score_reproducible,
        "total_score": total_score,
        "max_score": MAX_TOTAL_SCORE,
        "score_status": "COMPLETE" if score_reproducible else "INCOMPLETE",
        "gap_assessment": (
            "Score inputs (target_relevance, potency, selectivity, etc.) are absent from committed records. "
            "Scores cannot be deterministically computed without external author-provided score inputs."
            if not score_reproducible
            else "Score inputs available for evaluation."
        ),
        "human_review_required": True,
        "review_status": "PENDING",
    }


def build_contract_from_candidate(record: Dict[str, Any]) -> SharedEvidenceContract:
    """
    Wrap a candidate discovery record into the versioned SharedEvidenceContract.
    """
    inspection = inspect_candidate_record(record)
    candidate_id = inspection["candidate_id"]
    compound_name = inspection["compound_name"]

    raw_provenance = record.get("provenance")
    provenance = copy.deepcopy(raw_provenance) if isinstance(raw_provenance, dict) else {}
    source_url = record.get("source_url")
    source_gaps = inspection["source_gaps"]
    notes = inspection["gap_assessment"]
    if source_gaps:
        notes += f" Missing source fields: {', '.join(source_gaps)}."
    if inspection["data_origin"] == "UNKNOWN":
        notes += " Data origin is unverified."

    contract_dict = {
        "evidence_id": f"EV-DISC-{candidate_id}",
        "source_record_id": candidate_id,
        "source": str(record.get("source_database") or ""),
        "source_url": source_url.strip() if isinstance(source_url, str) else "",
        "drug_name": compound_name,
        "drug_identifier": str(record.get("molecular_identifier") or ""),
        "evidence_type": "Drug discovery candidate record",
        "event_date": None,
        "retrieved_at": record["retrieved_at"].strip() if _has_text(record.get("retrieved_at")) else "",
        "schema_version": "1.0.0",
        "provenance": provenance,
        "data_origin": inspection["data_origin"],
        "adverse_event": str(record.get("safety_toxicity") or "UNKNOWN"),
        "validation_status": (
            "VALID"
            if inspection["score_reproducible"] and not source_gaps and inspection["data_origin"] != "UNKNOWN"
            else "REVIEW_REQUIRED"
        ),
        "duplicate_status": "UNIQUE",
        "conflict_status": "NO_CONFLICT",
        "human_review_status": "PENDING",
        "producer_record": record,
        "producer_validation_status": inspection["score_status"],
        "notes": f"Target: {record.get('target')}. Mechanism: {record.get('mechanism_of_action')}. {notes}",
    }

    contract = from_evidence_record(
        contract_dict,
        validation_status=contract_dict["validation_status"],
        duplicate_status=contract_dict["duplicate_status"],
        conflict_status=contract_dict["conflict_status"],
        human_review_status=contract_dict["human_review_status"],
        producer_record=record,
        producer_validation_status=inspection["score_status"],
        notes=contract_dict["notes"],
    )
    return contract


def validate_candidate_through_qc(record: Dict[str, Any]) -> Dict[str, Any]:
    """
    Bridge a candidate record through Shyamal's Preclinical QC Engine.
    """
    contract = build_contract_from_candidate(record)
    qc_record = build_qc_record_from_contract(contract.to_dict())
    # Override category explicitly to Preclinical for candidate evaluation
    qc_record["evidence_category"] = "Preclinical"
    source_gaps = inspect_candidate_record(record)["source_gaps"]
    if (source_gaps or contract.data_origin == "UNKNOWN") and qc_record["synthetic_data_declaration"] == "REAL / SOURCE-VERIFIED":
        # The QC schema has no unverified-source declaration. Leave it invalid for review.
        qc_record["synthetic_data_declaration"] = ""
    return {**validate_qc_record(qc_record), "source_gaps": source_gaps}
