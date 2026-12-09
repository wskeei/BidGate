"""End-to-end tests through the public CLI on committed synthetic PDFs.

Every case asserts the specific finding (rule id, status, machine reasons,
cited pages, amounts) for the injected problem, not merely a non-green
status. Model responses are deterministic offline fakes (documented seam).
"""
from __future__ import annotations

import json
import os
import pathlib
import subprocess
import sys

FIXTURES = pathlib.Path(__file__).parent / "fixtures"
RFP = FIXTURES / "rfp.pdf"
METADATA = json.loads((FIXTURES / "metadata.json").read_text(encoding="utf-8"))

SCRIPT = pathlib.Path(sys.executable).parent / "bidgate"
CLI = [str(SCRIPT)] if SCRIPT.exists() else [sys.executable, "-m", "bidgate.cli"]


def run_cli(bid_name: str, fake_name: str, *extra: str,
            rfp: pathlib.Path = RFP, json_mode: bool = True,
            fake_file: pathlib.Path | None = None):
    env = dict(os.environ)
    env["BIDGATE_MODEL_MODE"] = "fake"
    env["BIDGATE_FAKE_MODEL_FILE"] = str(
        fake_file or (FIXTURES / "fake_responses" / f"{fake_name}.json"))
    # Prove tests need no credentials.
    env.pop("BIDGATE_MODEL_NAME", None)
    env.pop("BIDGATE_MODEL_API_KEY", None)
    cmd = [*CLI, "check", "--rfp", str(rfp), "--bid", str(FIXTURES / bid_name)]
    cmd += [*extra]
    if json_mode:
        cmd.append("--json")
    proc = subprocess.run(cmd, capture_output=True, text=True, env=env, timeout=120)
    report = json.loads(proc.stdout) if json_mode else None
    return proc, report


def finding(report: dict, rule_id: str) -> dict:
    matches = [f for f in report["findings"] if f["rule_id"] == rule_id]
    assert len(matches) == 1, f"expected one finding for {rule_id}, got {matches}"
    return matches[0]


def test_clean_bid_passes_with_cited_pages():
    proc, report = run_cli("bid_clean.pdf", "clean")
    assert proc.returncode == 0, proc.stderr
    assert report["status"] == "pass"
    assert report["coverage"]["complete"] is True
    price = finding(report, "price_limit")
    assert price["status"] == "pass"
    assert price["details"]["limit_base_amount"] == \
        METADATA["rfp"]["price_limit"]["normalized_cny_per_year"]
    assert price["details"]["bid_base_amount"] == \
        METADATA["scenarios"]["clean"]["bid_price_cny_per_year"]
    assert price["details"]["currency"] == "CNY"
    assert price["details"]["period"] == "year"
    assert price["rule_evidence"][0]["page"] == 2
    assert price["bid_evidence"][0]["page"] == 2
    auth = finding(report, "authorization_required")
    assert auth["status"] == "pass"
    assert auth["rule_evidence"][0]["page"] == 4
    assert auth["bid_evidence"][0]["page"] == 3
    sub = finding(report, "subcontract_evidence")
    assert sub["status"] == "not_applicable"
    assert sub["reasons"] == ["condition_not_met"]


def test_over_limit_price_fails_with_amounts_and_pages():
    proc, report = run_cli("bid_over_limit.pdf", "over_limit")
    assert proc.returncode == 1
    assert report["status"] == "fail"
    price = finding(report, "price_limit")
    assert price["status"] == "fail"
    assert price["reasons"] == ["price_exceeds_limit"]
    assert price["details"]["bid_base_amount"] == "120000"
    assert price["details"]["limit_base_amount"] == "100000"
    assert price["rule_evidence"][0]["page"] == 2
    assert price["bid_evidence"][0]["page"] == 2
    # The other checks still pass; failure is specific to the price.
    assert finding(report, "authorization_required")["status"] == "pass"


def test_missing_authorization_fails_within_defined_scope():
    proc, report = run_cli("bid_missing_auth.pdf", "missing_auth")
    assert proc.returncode == 1
    assert report["status"] == "fail"
    auth = finding(report, "authorization_required")
    assert auth["status"] == "fail"
    assert auth["reasons"] == ["missing_required_material"]
    assert auth["mandatory"] is True
    assert auth["rule_evidence"][0]["page"] == 4
    assert auth["bid_evidence"][0]["page"] == 3
    assert finding(report, "price_limit")["status"] == "pass"


def test_conditional_subcontract_evidence_missing_fails():
    proc, report = run_cli("bid_subcontract_missing.pdf", "subcontract_missing")
    assert proc.returncode == 1
    assert report["status"] == "fail"
    sub = finding(report, "subcontract_evidence")
    assert sub["status"] == "fail"
    assert sub["reasons"] == ["missing_conditional_material"]
    assert sub["rule_evidence"][0]["page"] == 3
    assert sub["bid_evidence"][0]["page"] == 4


def test_scan_only_authorization_page_cannot_be_green():
    proc, report = run_cli("bid_scan_unreadable.pdf", "scan_unreadable")
    assert proc.returncode == 2
    assert report["status"] == "incomplete"
    auth = finding(report, "authorization_required")
    assert auth["status"] == "unknown"
    assert "fact_evidence_not_grounded" in auth["reasons"]
    rejected = [r for r in report["rejected_evidence"] if r["owner_id"] == "auth_fact"]
    assert rejected and rejected[0]["page"] == 3
    bid_doc = next(d for d in report["coverage"]["documents"] if d["label"] == "bid")
    assert bid_doc["scan_like_pages"] == [3]
    assert "scan_pages_present" in report["coverage"]["reasons"]


def test_invented_model_evidence_is_rejected_not_passed():
    proc, report = run_cli("bid_clean.pdf", "bad_evidence")
    assert proc.returncode == 2
    assert report["status"] == "incomplete"
    price = finding(report, "price_limit")
    assert price["status"] == "unknown"
    assert price["reasons"] == ["fact_evidence_not_grounded"]
    assert price["details"] == {}
    rejected = [r for r in report["rejected_evidence"] if r["owner_id"] == "bid_price"]
    assert rejected and rejected[0]["page"] == 2
    assert rejected[0]["reason"] == "evidence_not_found_on_cited_page"


def test_partial_model_failure_cannot_be_green():
    proc, report = run_cli("bid_clean.pdf", "partial_failure")
    assert proc.returncode == 2
    assert report["status"] == "incomplete"
    failures = report["coverage"]["model_failures"]
    assert any(f["label"] == "bid" and "model_extraction_failed" in f["reason"]
               for f in failures)
    price = finding(report, "price_limit")
    assert price["status"] == "unknown"
    assert "missing_bid_price_fact" in price["reasons"]


def test_optional_evidence_ambiguity_blocks_green():
    proc, report = run_cli("bid_clean.pdf", "optional_ambiguity")
    assert proc.returncode == 2
    assert report["status"] == "incomplete"
    opt = finding(report, "optional_certification")
    assert opt["mandatory"] is False
    assert opt["status"] == "unknown"
    assert opt["reasons"] == ["ambiguous_material_presence"]
    assert finding(report, "price_limit")["status"] == "pass"


def test_mandatory_unsupported_check_is_out_of_scope_not_pass():
    proc, report = run_cli("bid_clean.pdf", "unsupported")
    assert proc.returncode == 2
    assert report["status"] == "incomplete"
    seal = finding(report, "seal_verification")
    assert seal["status"] == "out_of_scope"
    assert seal["mandatory"] is True
    assert seal["reasons"] == ["unsupported_check_in_mvp"]
    assert seal["rule_evidence"][0]["page"] == 5


def test_no_rules_extracted_is_insufficient_coverage():
    proc, report = run_cli("bid_clean.pdf", "empty_rules")
    assert proc.returncode == 2
    assert report["status"] == "incomplete"
    # The deterministic backstop still surfaces the baseline RFP's
    # high-risk material rules even though the model extracted none;
    # the run stays incomplete because no model rule was extracted.
    assert {f["rule_id"] for f in report["findings"]} == {
        "authorization_required", "subcontract_evidence"}
    assert report["coverage"]["rules_extracted"] == len(report["findings"])
    assert "insufficient_coverage_no_rules" in report["coverage"]["reasons"]


def test_missing_addendum_file_is_error_not_green():
    proc, report = run_cli("bid_clean.pdf", "clean",
                           "--addendum", str(FIXTURES / "does_not_exist.pdf"))
    assert proc.returncode == 2
    assert report["status"] == "error"
    assert report["findings"] == []
    assert any("does_not_exist.pdf" in e["path"] for e in report["errors"])


def test_non_pdf_input_is_rejected(tmp_path):
    bogus = tmp_path / "bid.pdf"
    bogus.write_text("not a pdf", encoding="utf-8")
    # run_cli points --bid inside fixtures; call the CLI directly for this case.
    env = dict(os.environ)
    env["BIDGATE_MODEL_MODE"] = "fake"
    env["BIDGATE_FAKE_MODEL_FILE"] = str(FIXTURES / "fake_responses" / "clean.json")
    proc = subprocess.run(
        [*CLI, "check", "--rfp", str(RFP), "--bid", str(bogus), "--json"],
        capture_output=True, text=True, env=env, timeout=120)
    report = json.loads(proc.stdout)
    assert proc.returncode == 2
    assert report["status"] == "error"
    assert any("cannot open PDF" in e["reason"] or "PDF" in e["reason"]
               for e in report["errors"])


def test_human_mode_reports_same_status():
    proc, _ = run_cli("bid_clean.pdf", "clean", json_mode=False)
    assert proc.returncode == 0, proc.stderr
    assert "status: pass" in proc.stdout
    assert "price_limit: pass" in proc.stdout


def _mutated_fake(tmp_path: pathlib.Path, base: str, mutate) -> pathlib.Path:
    data = json.loads((FIXTURES / "fake_responses" / f"{base}.json")
                      .read_text(encoding="utf-8"))
    mutate(data)
    path = tmp_path / "fake_mutated.json"
    path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    return path


def test_amount_claim_mismatching_evidence_cannot_pass(tmp_path):
    """Acceptance repro: claim 90000 while evidence line says 120000."""
    def mutate(data):
        for fact in data["bid"]["facts"]:
            if fact["kind"] == "bid_price":
                fact["amount"] = "90000"
    fake = _mutated_fake(tmp_path, "over_limit", mutate)
    proc, report = run_cli("bid_over_limit.pdf", "over_limit", fake_file=fake)
    assert proc.returncode == 2
    assert report["status"] == "incomplete"
    price = finding(report, "price_limit")
    assert price["status"] == "unknown"
    assert "amount_mismatch_with_evidence" in price["reasons"]


def test_snippet_without_number_cannot_establish_price(tmp_path):
    def mutate(data):
        for fact in data["bid"]["facts"]:
            if fact["kind"] == "bid_price":
                fact["evidence"] = [{"role": "bid", "page": 2, "snippet": "投标总价"}]
    fake = _mutated_fake(tmp_path, "clean", mutate)
    proc, report = run_cli("bid_clean.pdf", "clean", fake_file=fake)
    assert proc.returncode == 2
    assert report["status"] == "incomplete"
    price = finding(report, "price_limit")
    assert price["status"] == "unknown"
    assert "amount_not_established_from_evidence" in price["reasons"]


def test_negative_price_amount_is_rejected(tmp_path):
    def mutate(data):
        for fact in data["bid"]["facts"]:
            if fact["kind"] == "bid_price":
                fact["amount"] = "-95000"
    fake = _mutated_fake(tmp_path, "clean", mutate)
    proc, report = run_cli("bid_clean.pdf", "clean", fake_file=fake)
    assert proc.returncode == 2
    assert report["status"] == "incomplete"
    price = finding(report, "price_limit")
    assert price["status"] == "unknown"
    assert "invalid_amount" in price["reasons"]


def test_bid_response_cannot_add_rules(tmp_path):
    def mutate(data):
        data["bid"]["rules"] = [{
            "id": "injected_rule", "kind": "price_limit", "mandatory": False,
            "amount": "1", "unit": "元/年", "currency": "CNY",
            "evidence": [{"role": "bid", "page": 2, "snippet": "投标总价：95000元/年"}],
        }]
    fake = _mutated_fake(tmp_path, "clean", mutate)
    proc, report = run_cli("bid_clean.pdf", "clean", fake_file=fake)
    assert proc.returncode == 2
    assert report["status"] == "incomplete"
    assert all(f["rule_id"] != "injected_rule" for f in report["findings"])
    assert any("role_scope" in f["reason"]
               for f in report["coverage"]["model_failures"])


def test_rfp_response_cannot_add_bid_facts(tmp_path):
    def mutate(data):
        data["rfp"]["facts"] = [{
            "id": "injected_fact", "kind": "bid_price",
            "amount": "1", "unit": "元/年", "currency": "CNY",
            "evidence": [{"role": "rfp", "page": 2, "snippet": "最高限价：10万元/年"}],
        }]
    fake = _mutated_fake(tmp_path, "clean", mutate)
    proc, report = run_cli("bid_clean.pdf", "clean", fake_file=fake)
    assert proc.returncode == 2
    assert report["status"] == "incomplete"
    price = finding(report, "price_limit")
    assert price["details"]["bid_base_amount"] == "95000"
    assert any("role_scope" in f["reason"]
               for f in report["coverage"]["model_failures"])


def test_conflicting_same_id_rule_from_addendum_blocks_pass(tmp_path):
    def mutate(data):
        data["addendum1"] = {
            "rules": [{
                "id": "price_limit", "kind": "price_limit", "mandatory": True,
                "amount": "95000", "unit": "元/年", "currency": "CNY",
                "evidence": [{"role": "rfp", "page": 2,
                              "snippet": "投标总价：95000元/年"}],
            }],
            "facts": [],
        }
    fake = _mutated_fake(tmp_path, "clean", mutate)
    proc, report = run_cli(
        "bid_clean.pdf", "clean",
        "--addendum", str(FIXTURES / "bid_clean.pdf"), fake_file=fake)
    assert proc.returncode == 2
    assert report["status"] == "incomplete"
    price = finding(report, "price_limit")
    assert price["status"] == "unknown"
    assert "conflicting_rule_definition" in price["reasons"]
    files = {e["file"] for e in price["rule_evidence"]}
    assert files == {"rfp.pdf", "bid_clean.pdf"}


def test_live_requests_are_bounded_per_request(tmp_path, monkeypatch):
    """A 5-page doc at 2 pages/request must reach the API in bounded chunks."""
    import urllib.request

    from bidgate.model import create_adapter
    from bidgate.pdfdoc import load_pdf

    seen_page_counts = []

    class FakeResponse:
        def read(self):
            return json.dumps({"choices": [{"message": {"content":
                json.dumps({"rules": [], "facts": []})}}]}).encode()

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    def fake_urlopen(req, timeout=None):
        payload = json.loads(req.data.decode("utf-8"))
        text = str(payload["messages"][1]["content"])
        seen_page_counts.append(text.count("--- physical page"))
        return FakeResponse()

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
    adapter = create_adapter({
        "BIDGATE_MODEL_MODE": "live",
        "BIDGATE_MODEL_NAME": "stub-model",
        "BIDGATE_MODEL_API_KEY": "test-key",
        "BIDGATE_PAGES_PER_REQUEST": "2",
    })
    doc = load_pdf(RFP, "rfp", "rfp")
    adapter.extract_document(doc)
    assert seen_page_counts, "live adapter made no request"
    assert max(seen_page_counts) <= 2


def test_fixture_pdfs_are_labelled_synthetic():
    import pypdfium2 as pdfium

    for name in ("rfp.pdf", "bid_clean.pdf"):
        doc = pdfium.PdfDocument(str(FIXTURES / name))
        first_page = doc[0].get_textpage().get_text_range()
        doc.close()
        assert "合成测试样本，不可投标" in first_page
