"""PR3 engine/CLI integration tests on committed synthetic PDFs.

Covers the behaviors the risk modules promise once wired into
``run_check``/CLI: an unconditional deterministic backstop, explicit
addendum supersession with scope proof, image candidates that only
promote with grounded bid supporting text, per-chunk coverage that
blocks green, and the verified ``report crop`` command. All inputs are
synthetic fixtures; model responses are deterministic fakes/stubs.
"""
from __future__ import annotations

import copy
import hashlib
import json
import os
import pathlib
import subprocess
import sys

import pytest

from bidgate.engine import run_check
from bidgate.model import ModelError

FIXTURES = pathlib.Path(__file__).parent / "fixtures"
HIGH_RISK = FIXTURES / "high_risk"
BASE_RFP = FIXTURES / "rfp.pdf"
CLEAN_FAKE = json.loads(
    (FIXTURES / "fake_responses" / "clean.json").read_text(encoding="utf-8"))
MISSING_AUTH_FAKE = json.loads(
    (FIXTURES / "fake_responses" / "missing_auth.json").read_text(encoding="utf-8"))

SCRIPT = pathlib.Path(sys.executable).parent / "bidgate"
CLI = [str(SCRIPT)] if SCRIPT.exists() else [sys.executable, "-m", "bidgate.cli"]


def write_fake(tmp_path: pathlib.Path, data: dict) -> pathlib.Path:
    path = tmp_path / "fake.json"
    path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    return path


def run_cli_check(tmp_path, fake_data, *, rfp, bid, extra=()):
    fake_path = write_fake(tmp_path, fake_data)
    env = dict(os.environ)
    env["BIDGATE_MODEL_MODE"] = "fake"
    env["BIDGATE_FAKE_MODEL_FILE"] = str(fake_path)
    env.pop("BIDGATE_MODEL_NAME", None)
    env.pop("BIDGATE_MODEL_API_KEY", None)
    cmd = [*CLI, "check", "--rfp", str(rfp), "--bid", str(bid), *extra, "--json"]
    proc = subprocess.run(cmd, capture_output=True, text=True, env=env, timeout=120)
    report = json.loads(proc.stdout)
    return proc, report


def cli_env(fake_path: pathlib.Path) -> dict:
    env = dict(os.environ)
    env["BIDGATE_MODEL_MODE"] = "fake"
    env["BIDGATE_FAKE_MODEL_FILE"] = str(fake_path)
    env.pop("BIDGATE_MODEL_NAME", None)
    env.pop("BIDGATE_MODEL_API_KEY", None)
    return env


def finding(report: dict, rule_id: str) -> dict:
    matches = [f for f in report["findings"] if f["rule_id"] == rule_id]
    assert len(matches) == 1, f"expected one {rule_id}, got {matches}"
    return matches[0]


def fact(fact_id, material_key, present, page, snippet, **overrides):
    data = {
        "id": fact_id, "kind": "material_presence",
        "material_key": material_key, "amount": None, "unit": None,
        "currency": None, "present": present, "exception_applies": False,
        "condition_met": None,
        "evidence": [{"role": "bid", "page": page, "snippet": snippet}],
    }
    data.update(overrides)
    return data


def high_risk_missing_bid() -> dict:
    return {"rules": [], "facts": [
        fact("auth_fact", "authorization_letter", False, 2, "授权书：未提供"),
        fact("sub_fact", "subcontractor_qualification", False, 3,
             "本投标文件不拟分包。", exception_applies=None, condition_met=False),
    ]}


def supersession_fake() -> dict:
    return {
        "rfp": {"rules": [], "facts": []},
        "addendum1": {"rules": [], "facts": []},
        "bid": high_risk_missing_bid(),
    }


def raw_candidate() -> dict:
    return {
        "id": "auth_img_1", "material_key": "authorization_letter", "page": 3,
        "bbox": {"x0": 0.05, "y0": 0.05, "x1": 0.95, "y1": 0.40},
        "apparent_fields": {
            "document_type": "授权书", "entity_name": "虚构测试员甲",
            "expiry_date": "2027-12-31", "lot": "第一标段",
            "readable": True, "apparent_seal_present": True,
            "apparent_signature_present": True,
        },
    }


# --- backstop through the CLI -------------------------------------------------


def test_omitted_authorization_rule_still_fails_via_backstop(tmp_path):
    data = copy.deepcopy(MISSING_AUTH_FAKE)
    data["rfp"] = {"rules": [], "facts": []}
    proc, report = run_cli_check(
        tmp_path, data, rfp=BASE_RFP, bid=FIXTURES / "bid_missing_auth.pdf")
    assert proc.returncode == 1, proc.stderr
    assert report["status"] == "fail"
    auth = finding(report, "authorization_required")
    assert auth["status"] == "fail"
    assert auth["mandatory"] is True
    assert auth["reasons"] == ["missing_required_material"]
    assert {e["page"] for e in auth["rule_evidence"]} == {4}
    assert {e["page"] for e in auth["bid_evidence"]} == {3}
    assert "insufficient_coverage_no_rules" in report["coverage"]["reasons"]


def test_clean_baseline_passes_with_chunk_coverage(tmp_path):
    proc, report = run_cli_check(
        tmp_path, copy.deepcopy(CLEAN_FAKE),
        rfp=BASE_RFP, bid=FIXTURES / "bid_clean.pdf")
    assert proc.returncode == 0, proc.stderr
    assert report["status"] == "pass"
    assert report["coverage"]["complete"] is True
    assert finding(report, "authorization_required")["status"] == "pass"
    documents = {d["label"]: d for d in report["coverage"]["documents"]}
    assert documents["rfp"]["chunks"]
    assert documents["bid"]["chunks"]
    assert all(c["status"] == "success"
               for d in documents.values() for c in d["chunks"])
    assert report["coverage"]["processing"]["chunks"]


# --- explicit supersession through the CLI ------------------------------------


def test_explicit_supersession_applied_waives_authorization(tmp_path):
    proc, report = run_cli_check(
        tmp_path, supersession_fake(),
        rfp=HIGH_RISK / "rfp_high_risk.pdf",
        bid=HIGH_RISK / "bid_high_risk_missing.pdf",
        extra=("--addendum", str(HIGH_RISK / "rfp_addendum_supersede_auth.pdf")))
    assert proc.returncode == 2, proc.stderr
    assert report["status"] == "incomplete"  # scope remains unknown
    auth = finding(report, "authorization_required")
    assert auth["status"] == "not_applicable"
    assert auth["reasons"] == ["material_waived_by_explicit_replacement"]
    assert {e["source_label"] for e in auth["rule_evidence"]} == {"addendum1"}
    assert auth["rule_evidence"][0]["page"] == 2
    record = auth["details"]["supersession"]
    assert record["status"] == "applied"
    assert record["reason"] == "explicit_replacement_applied"
    assert {s["label"] for s in record["original_sources"]} == {"rfp"}
    assert any(s["label"] == "addendum1" and s["page"] == 2
               for s in record["replacement_sources"])


@pytest.mark.parametrize("addendum,reason", [
    ("rfp_addendum_conflict_scope.pdf", "scope_incompatible"),
    ("rfp_addendum_date_only.pdf", "scope_unproven"),
])
def test_unproven_supersession_stays_unknown_with_both_citations(
        tmp_path, addendum, reason):
    proc, report = run_cli_check(
        tmp_path, supersession_fake(),
        rfp=HIGH_RISK / "rfp_high_risk.pdf",
        bid=HIGH_RISK / "bid_high_risk_missing.pdf",
        extra=("--addendum", str(HIGH_RISK / addendum)))
    assert proc.returncode == 2, proc.stderr
    assert report["status"] == "incomplete"
    auth = finding(report, "authorization_required")
    assert auth["status"] == "unknown"
    assert auth["reasons"] == ["conflicting_rule_definition"]
    assert {e["source_label"] for e in auth["rule_evidence"]} == {
        "rfp", "addendum1"}
    record = auth["details"]["supersession"]
    assert record["status"] == "unknown"
    assert record["reason"] == reason


# --- image candidates through the CLI -----------------------------------------


def test_scan_candidate_alone_stays_unknown(tmp_path):
    data = {"rfp": {"rules": [], "facts": []},
            "bid": {"rules": [], "facts": [],
                    "image_candidates": [raw_candidate()]}}
    proc, report = run_cli_check(
        tmp_path, data, rfp=HIGH_RISK / "rfp_high_risk.pdf",
        bid=HIGH_RISK / "bid_scan_auth.pdf")
    assert proc.returncode == 2, proc.stderr
    assert report["status"] == "incomplete"
    assert len(report["image_candidates"]) == 1
    candidate = report["image_candidates"][0]
    assert candidate["candidate_id"] == "auth_img_1"
    assert candidate["status"] == "unknown"
    assert candidate["promotion_status"] == "not_promoted"
    auth = finding(report, "authorization_required")
    assert auth["status"] == "unknown"


def test_scan_candidate_promoted_by_supporting_bid_facts(tmp_path):
    auth_fact = {
        "id": "auth_fact", "kind": "material_presence",
        "material_key": "authorization_letter", "amount": None, "unit": None,
        "currency": None, "present": None, "exception_applies": None,
        "condition_met": None,
        "evidence": [
            {"role": "bid", "page": 2, "snippet": "授权代表：虚构测试员甲"},
            {"role": "bid", "page": 2, "snippet": "授权书有效期至：2027-12-31"},
            {"role": "bid", "page": 2, "snippet": "标段：第一标段"},
        ],
    }
    data = {"rfp": {"rules": [], "facts": []},
            "bid": {"rules": [], "facts": [auth_fact],
                    "image_candidates": [raw_candidate()]}}
    proc, report = run_cli_check(
        tmp_path, data, rfp=HIGH_RISK / "rfp_high_risk.pdf",
        bid=HIGH_RISK / "bid_scan_auth.pdf",
        extra=("--as-of", "2026-01-01"))
    assert proc.returncode == 2, proc.stderr
    assert report["status"] == "incomplete"  # scan pages + unknown scope
    candidate = report["image_candidates"][0]
    assert candidate["promotion_status"] == "promoted"
    assert candidate["fields"]["expiry_date"]["as_of"] == "2026-01-01"
    auth = finding(report, "authorization_required")
    assert auth["status"] == "pass"
    assert auth["bid_evidence"]


# --- chunk coverage blockers via run_check stubs ------------------------------


def _chunk(label, role, status="success", **overrides):
    record = {"label": label, "role": role, "page_start": 1, "page_end": 4,
              "status": status, "rules_count": 0, "facts_count": 0,
              "image_candidates_count": 0, "scan_pages": [],
              "scan_render_failures": [], "reason": None, "reason_code": None}
    record.update(overrides)
    return record


class PartialChunkFailureAdapter:
    def report_config(self):
        return {"mode": "harness", "model": "stub", "base_url": None}

    def extract_document(self, doc):
        if doc.label == "bid":
            raise ModelError(
                "chunk boom",
                chunk_records=(_chunk("bid", "bid", status="failed",
                                      facts_count=3, reason="boom",
                                      reason_code="chunk_failed"),),
                partial={"rules": [],
                         "facts": copy.deepcopy(CLEAN_FAKE["bid"]["facts"]),
                         "image_candidates": []})
        return {"rules": copy.deepcopy(CLEAN_FAKE["rfp"]["rules"]),
                "facts": [], "image_candidates": [],
                "chunk_records": [_chunk(doc.label, doc.role, page_end=5)]}


def test_chunk_failure_partial_preserved_but_blocks_pass():
    report, code = run_check(
        BASE_RFP, FIXTURES / "bid_clean.pdf",
        extraction_adapter=PartialChunkFailureAdapter())
    assert code == 2
    assert report["status"] == "incomplete"
    assert "model_chunk_failed" in report["coverage"]["reasons"]
    documents = {d["label"]: d for d in report["coverage"]["documents"]}
    assert documents["bid"]["chunks"][0]["status"] == "failed"
    # Partial extraction from successful chunks is preserved and judged.
    assert finding(report, "authorization_required")["status"] == "pass"
    assert finding(report, "price_limit")["status"] == "pass"


class ScanRenderFailureAdapter:
    def report_config(self):
        return {"mode": "harness", "model": "stub", "base_url": None}

    def extract_document(self, doc):
        source = CLEAN_FAKE["rfp"] if doc.role == "rfp" else CLEAN_FAKE["bid"]
        failure = {"page": 3, "reason": "render boom"}
        return {"rules": copy.deepcopy(source.get("rules", [])),
                "facts": copy.deepcopy(source.get("facts", [])),
                "image_candidates": [],
                "chunk_records": [
                    _chunk(doc.label, doc.role,
                           scan_render_failures=[failure])]}


def test_scan_render_failure_blocks_pass():
    report, code = run_check(
        BASE_RFP, FIXTURES / "bid_clean.pdf",
        extraction_adapter=ScanRenderFailureAdapter())
    assert code == 2
    assert report["status"] == "incomplete"
    assert "scan_render_failed" in report["coverage"]["reasons"]
    assert report["coverage"]["complete"] is False
    assert finding(report, "authorization_required")["status"] == "pass"


# --- report crop end to end ----------------------------------------------------


def test_report_crop_e2e_and_stale_guards(tmp_path):
    bid_copy = tmp_path / "bid_scan_auth.pdf"
    bid_copy.write_bytes((HIGH_RISK / "bid_scan_auth.pdf").read_bytes())
    reports_dir = tmp_path / "runs"
    data = {"rfp": {"rules": [], "facts": []},
            "bid": {"rules": [], "facts": [],
                    "image_candidates": [raw_candidate()]}}
    fake_path = write_fake(tmp_path, data)
    env = cli_env(fake_path)
    proc = subprocess.run(
        [*CLI, "check", "--rfp", str(HIGH_RISK / "rfp_high_risk.pdf"),
         "--bid", str(bid_copy), "--report-dir", str(reports_dir), "--json"],
        capture_output=True, text=True, env=env, timeout=120)
    assert proc.returncode == 2, proc.stderr
    report = json.loads(proc.stdout)
    run_id = report["run_id"]
    assert report["image_candidates"][0]["candidate_id"] == "auth_img_1"

    out = tmp_path / "crop.png"
    crop = subprocess.run(
        [*CLI, "report", "crop", run_id, "auth_img_1",
         "--output", str(out), "--report-dir", str(reports_dir), "--json"],
        capture_output=True, text=True, env=env, timeout=120)
    assert crop.returncode == 0, crop.stderr
    payload = json.loads(crop.stdout)
    png = out.read_bytes()
    assert png.startswith(b"\x89PNG")
    assert payload["crop_png_sha256"] == hashlib.sha256(png).hexdigest()
    assert payload["source_label"] == "bid"
    assert payload["page"] == 3

    # No silent overwrite.
    again = subprocess.run(
        [*CLI, "report", "crop", run_id, "auth_img_1",
         "--output", str(out), "--report-dir", str(reports_dir), "--json"],
        capture_output=True, text=True, env=env, timeout=120)
    assert again.returncode == 2
    assert out.read_bytes() == png

    # Unknown candidate writes nothing.
    unknown_out = tmp_path / "unknown.png"
    unknown = subprocess.run(
        [*CLI, "report", "crop", run_id, "no_such_candidate",
         "--output", str(unknown_out), "--report-dir", str(reports_dir),
         "--json"],
        capture_output=True, text=True, env=env, timeout=120)
    assert unknown.returncode == 2
    assert not unknown_out.exists()

    # A changed source byte makes the saved report stale: no crop written.
    with open(bid_copy, "ab") as fh:
        fh.write(b"x")
    stale_out = tmp_path / "stale.png"
    stale = subprocess.run(
        [*CLI, "report", "crop", run_id, "auth_img_1",
         "--output", str(stale_out), "--report-dir", str(reports_dir),
         "--json"],
        capture_output=True, text=True, env=env, timeout=120)
    assert stale.returncode == 2
    assert not stale_out.exists()
    assert json.loads(stale.stdout)["valid"] is False
