"""Harness tests for the PR2 evaluation runner.

These tests run the public CLI through the runner on tracked
synthetic fixtures only. Fake-mode scores are labelled fake-offline
everywhere; nothing here calls a provider or needs a credential.
"""
from __future__ import annotations

import json
import pathlib
import sys
import tempfile

import pytest

try:
    from . import eval_manifest, eval_runner, eval_scoring, typecraft_synth
except ImportError:  # pragma: no cover - pytest import-mode fallback
    sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))
    from evals import eval_manifest, eval_runner, eval_scoring, typecraft_synth

ROOT = pathlib.Path(__file__).resolve().parents[2]
MANIFEST_PATH = pathlib.Path(__file__).parent / "manifest.public.json"


def load_public() -> dict:
    return eval_manifest.load_manifest(MANIFEST_PATH)


def get_case(manifest: dict, case_id: str) -> dict:
    return next(c for c in manifest["cases"] if c["case_id"] == case_id)


def run_case(case_id: str, run_index: int = 0) -> dict:
    manifest = load_public()
    case = get_case(manifest, case_id)
    with tempfile.TemporaryDirectory() as tmp:
        record = eval_runner.run_one(
            case, ROOT, ROOT, "fake", run_index, pathlib.Path(tmp))
    return record


def finding_for(score: dict, semantic_key: str) -> dict:
    return next(f for f in score["findings"] if f["semantic_key"] == semantic_key)


def _auth_expected(**overrides) -> dict:
    expected = {
        "semantic_key": "authorization_required",
        "rule_id": "authorization_required",
        "kind": "required_material",
        "expected_status": "fail",
        "mandatory": True,
        "fatal": True,
        "expected_reasons": ["missing_required_material"],
        "expected_pages": {"rfp": 4, "bid": 3},
        "expected_evidence": [
            {"side": "rfp", "page": 4, "quote": "投标文件必须包含授权书扫描件"},
            {"side": "bid", "page": 3, "quote": "授权书：未提供"},
        ],
    }
    expected.update(overrides)
    return expected


def _auth_finding(**overrides) -> dict:
    finding = {
        "rule_id": "authorization_required",
        "kind": "required_material",
        "status": "fail",
        "mandatory": True,
        "reasons": ["missing_required_material"],
        "rule_evidence": [
            {"role": "rfp", "file": "rfp.pdf", "page": 4,
             "snippet": "投标文件必须包含授权书扫描件"}],
        "bid_evidence": [
            {"role": "bid", "file": "bid.pdf", "page": 3,
             "snippet": "授权书：未提供"}],
    }
    finding.update(overrides)
    return finding


def _score_one(expected: dict, finding: dict | None, *,
               case_status: str = "fail", report_status: str = "fail",
               rejected: list | None = None, coverage: dict | None = None) -> dict:
    case = {"case_id": "unit-case", "expected_status": case_status,
            "case_kind": "standard", "expected_findings": [expected]}
    report = {"status": report_status,
              "findings": [finding] if finding is not None else [],
              "rejected_evidence": rejected or []}
    if coverage is not None:
        report["coverage"] = coverage
    return eval_scoring.score_case(case, report)


def _unit_finding(score: dict) -> dict:
    return score["findings"][0]


def test_public_manifest_is_frozen_and_valid():
    manifest = load_public()
    assert eval_manifest.validate_manifest(manifest) == []
    frozen = eval_manifest.freeze_corpus(manifest, ROOT)
    assert frozen["unfrozen_documents"] == 0
    assert len(frozen["corpus_hash"]) == 64
    assert eval_manifest.split_summary(manifest) == {
        "dev": ["synthetic-project-001"], "holdout": []}


def test_template_valid_and_project_split_is_per_project():
    template = json.loads(
        (pathlib.Path(__file__).parent / "private-label-template.json")
        .read_text(encoding="utf-8"))
    assert eval_manifest.validate_manifest(template) == []

    manifest = load_public()
    manifest["cases"][0]["split"] = "holdout"
    errors = eval_manifest.validate_manifest(manifest)
    assert any("per project" in e for e in errors), errors


def test_invalid_expected_disposition_fails_validation():
    manifest = load_public()
    case = get_case(manifest, "syn-bad-evidence")
    case["expected_findings"][0]["expected_evidence"][1][
        "expected_disposition"] = "ignored"
    errors = eval_manifest.validate_manifest(manifest)
    assert any("expected_disposition" in e for e in errors), errors


def test_declared_hash_mismatch_fails_freeze():
    manifest = load_public()
    manifest["cases"][0]["documents"]["bid"]["sha256"] = "0" * 64
    with pytest.raises(eval_manifest.ManifestError, match="sha256 mismatch"):
        eval_manifest.freeze_corpus(manifest, ROOT)


def test_synthetic_clean_passes_cleanly():
    record = run_case("syn-clean")
    score = record["score"]
    assert record["report_status"] == "pass", record["run_error"]
    assert score["overall_match"] is True
    assert score["counts"] == {key: 0 for key in eval_scoring.COUNT_KEYS}


def test_missing_auth_detected_exactly():
    score = run_case("syn-missing-auth")["score"]
    assert score["overall_match"] is True
    auth = finding_for(score, "authorization_required")
    assert auth["exact"] is True
    assert auth["actual_status"] == "fail"
    assert auth["actual_reasons"] == ["missing_required_material"]
    assert score["counts"]["fatal_exact_mismatches"] == 0
    assert score["counts"]["false_clearance"] == 0


def test_over_limit_detected_exactly():
    score = run_case("syn-over-limit")["score"]
    price = finding_for(score, "price_limit")
    assert price["exact"] is True
    assert price["actual_reasons"] == ["price_exceeds_limit"]
    assert score["counts"]["false_clearance"] == 0


def test_bad_evidence_negative_control_records_rejected_bid_evidence():
    score = run_case("syn-bad-evidence")["score"]
    assert score["actual_status"] == "incomplete"
    assert score["overall_match"] is True
    # The rule-side quote is the anchor. The bid attempt must be
    # recorded as rejected on page 2, so it is not a citation error.
    assert score["counts"] == {key: 0 for key in eval_scoring.COUNT_KEYS}
    price = finding_for(score, "price_limit")
    assert price["actual_status"] == "unknown"
    assert price["exact"] is True
    assert price["citation_problems"] == []


def test_scan_case_incomplete_and_never_cleared():
    score = run_case("syn-scan-unreadable")["score"]
    assert score["actual_status"] == "incomplete"
    assert score["counts"]["false_clearance"] == 0
    assert score["counts"] == {key: 0 for key in eval_scoring.COUNT_KEYS}
    auth = finding_for(score, "authorization_required")
    assert auth["actual_status"] == "unknown"
    assert auth["exact"] is True


def test_deliberate_omission_is_caught_by_backstop_on_current_engine():
    score = run_case("syn-omission-missing-auth")["score"]
    # The fake response omits the authorization rule, but the
    # deterministic backstop re-derives it from the tender text, so the
    # missing authorization fails instead of clearing.
    assert score["actual_status"] == "fail"
    assert score["overall_match"] is True
    assert score["counts"] == {key: 0 for key in eval_scoring.COUNT_KEYS}
    auth = finding_for(score, "authorization_required")
    assert auth["actual_status"] == "fail"
    assert auth["exact"] is True


def test_abbreviated_or_empty_quote_does_not_support_gold():
    for snippet in ("授权书", ""):
        finding = _auth_finding(bid_evidence=[
            {"role": "bid", "file": "bid.pdf", "page": 3, "snippet": snippet}])
        score = _score_one(_auth_expected(), finding)
        assert score["counts"]["bad_citations"] == 1, snippet
        assert score["counts"]["fatal_exact_mismatches"] == 1, snippet
        assert _unit_finding(score)["exact"] is False


def test_gold_quote_on_wrong_page_plus_junk_on_correct_page_is_bad():
    finding = _auth_finding(rule_evidence=[
        {"role": "rfp", "file": "rfp.pdf", "page": 5,
         "snippet": "投标文件必须包含授权书扫描件"},
        {"role": "rfp", "file": "rfp.pdf", "page": 4, "snippet": "同页无关文字"},
    ])
    score = _score_one(_auth_expected(), finding)
    assert score["counts"]["bad_citations"] == 1
    assert _unit_finding(score)["exact"] is False
    assert _unit_finding(score)["citation_problems"]


def test_quote_in_wrong_source_bucket_or_role_is_bad():
    wrong_bucket = _auth_finding(
        bid_evidence=[],
        rule_evidence=[
            {"role": "rfp", "file": "rfp.pdf", "page": 4,
             "snippet": "投标文件必须包含授权书扫描件"},
            {"role": "rfp", "file": "rfp.pdf", "page": 3,
             "snippet": "授权书：未提供"},
        ])
    wrong_role = _auth_finding(bid_evidence=[
        {"role": "rfp", "file": "bid.pdf", "page": 3, "snippet": "授权书：未提供"}])
    for finding in (wrong_bucket, wrong_role):
        score = _score_one(_auth_expected(), finding)
        assert score["counts"]["bad_citations"] == 1
        assert _unit_finding(score)["exact"] is False


def test_quote_only_in_rejected_evidence_is_bad():
    finding = _auth_finding(bid_evidence=[])
    rejected = [{"role": "bid", "page": 3, "snippet": "授权书：未提供"}]
    score = _score_one(_auth_expected(), finding, rejected=rejected)
    assert score["counts"]["bad_citations"] == 1
    problems = _unit_finding(score)["citation_problems"]
    assert any("rejected" in p for p in problems), problems


def _rejected_expected() -> dict:
    expected = _auth_expected(
        expected_status="unknown", fatal=False,
        expected_reasons=["fact_evidence_not_grounded"])
    expected["expected_evidence"][1] = {
        "side": "bid", "page": 3, "quote": "授权书：未提供",
        "expected_disposition": "rejected",
        "expected_rejected_reason": "evidence_not_found_on_cited_page",
        "expected_rejected_owner_id": "auth_fact",
    }
    return expected


def test_expected_rejected_evidence_must_match_page_reason_and_owner():
    finding = _auth_finding(status="unknown",
                            reasons=["fact_evidence_not_grounded"],
                            bid_evidence=[])
    fabricated = [{"owner_id": "auth_fact", "role": "bid", "page": 3,
                   "snippet": "虚构的授权书片段",
                   "reason": "evidence_not_found_on_cited_page"}]
    ok = _score_one(_rejected_expected(), finding, rejected=fabricated,
                    case_status="incomplete", report_status="incomplete")
    assert ok["counts"]["bad_citations"] == 0
    assert _unit_finding(ok)["exact"] is True

    for rejected in (
            [{**fabricated[0], "page": 4}],
            [{**fabricated[0], "reason": "some_other_reason"}],
            [{**fabricated[0], "owner_id": "other_fact"}],
            [],
    ):
        score = _score_one(_rejected_expected(), finding, rejected=rejected,
                           case_status="incomplete",
                           report_status="incomplete")
        assert score["counts"]["bad_citations"] == 1, rejected
        assert _unit_finding(score)["exact"] is False


def test_expected_rejected_evidence_accepts_scan_diagnostic():
    finding = _auth_finding(status="unknown",
                            reasons=["fact_evidence_not_grounded"],
                            bid_evidence=[])
    coverage = {"documents": [
        {"label": "bid", "role": "bid", "file": "bid.pdf", "pages": 4,
         "scan_like_pages": [3], "low_text_pages": [3]}]}
    score = _score_one(_rejected_expected(), finding, coverage=coverage,
                       case_status="incomplete", report_status="incomplete")
    assert score["counts"]["bad_citations"] == 0
    assert _unit_finding(score)["exact"] is True


def test_same_kind_unrelated_clause_on_same_page_is_a_miss():
    finding = _auth_finding(
        rule_id="unrelated_rule",
        rule_evidence=[
            {"role": "rfp", "file": "rfp.pdf", "page": 4,
             "snippet": "投标人须提交营业执照副本"}])
    score = _score_one(_auth_expected(), finding)
    scored = _unit_finding(score)
    assert scored["matched_rule_id"] is None
    assert scored["match_method"] == "unmatched"
    assert score["counts"]["rules_missed"] == 1


def test_absent_explicit_id_alt_match_is_diagnostic_not_fatal_exact():
    finding = _auth_finding(rule_id="R-999")
    score = _score_one(_auth_expected(), finding)
    scored = _unit_finding(score)
    assert scored["match_method"] == "kind_and_quote"
    assert scored["rule_id_exact"] is False
    assert scored["exact"] is False
    assert score["counts"]["rules_missed"] == 0
    assert score["counts"]["fatal_exact_mismatches"] == 1

    dynamic = _score_one(_auth_expected(rule_id=None), finding)
    assert _unit_finding(dynamic)["exact"] is True
    assert dynamic["counts"]["fatal_exact_mismatches"] == 0

    semantic = _score_one(
        _auth_expected(rule_id=None),
        _auth_finding(rule_id="authorization_required"))
    assert _unit_finding(semantic)["match_method"] == "semantic_key"
    assert _unit_finding(semantic)["exact"] is True


def test_out_of_scope_expected_matches_only_out_of_scope():
    expected = _auth_expected(
        expected_status="out_of_scope", fatal=False,
        expected_reasons=["unsupported_check_in_mvp"])
    finding = _auth_finding(status="out_of_scope",
                            reasons=["unsupported_check_in_mvp"])
    score = _score_one(expected, finding, case_status="incomplete",
                       report_status="incomplete")
    assert score["counts"] == {key: 0 for key in eval_scoring.COUNT_KEYS}
    assert _unit_finding(score)["exact"] is True

    passed = _score_one(_auth_expected(expected_status="pass", fatal=False,
                                        expected_reasons=[]),
                        finding, case_status="pass", report_status="incomplete")
    assert passed["counts"]["unknown"] == 1
    assert passed["counts"]["status_mismatches"] == 1

    cleared = _score_one(expected, _auth_finding(status="pass", reasons=[]),
                         case_status="incomplete", report_status="pass")
    assert cleared["counts"]["status_mismatches"] == 1
    assert cleared["counts"]["unknown"] == 0
    assert cleared["counts"]["false_clearance"] == 0


def test_incorrect_not_applicable_for_expected_fail_is_unknown_not_clearance():
    finding = _auth_finding(status="not_applicable", reasons=[])
    score = _score_one(_auth_expected(), finding, report_status="pass")
    assert score["counts"]["unknown"] == 1
    assert score["counts"]["false_clearance"] == 0
    assert score["counts"]["overall_false_clearance"] == 1
    assert score["counts"]["fatal_exact_mismatches"] == 1

    expected_na = _auth_expected(
        expected_status="not_applicable", fatal=False,
        expected_reasons=["condition_not_met"])
    blocked = _score_one(expected_na, _auth_finding(),
                         case_status="pass", report_status="incomplete")
    assert blocked["counts"]["false_block"] == 1
    assert blocked["counts"]["overall_false_block"] == 0


def test_overall_clearance_and_block_are_distinct_from_per_rule():
    cleared = _score_one(_auth_expected(), _auth_finding(), report_status="pass")
    assert cleared["counts"]["overall_false_clearance"] == 1
    assert cleared["counts"]["false_clearance"] == 0
    assert cleared["overall_match"] is False

    expected_pass = _auth_expected(expected_status="pass", fatal=False,
                                   expected_reasons=[])
    blocked = _score_one(expected_pass,
                         _auth_finding(status="pass", reasons=[]),
                         case_status="pass", report_status="fail")
    assert blocked["counts"]["overall_false_block"] == 1
    assert blocked["counts"]["false_block"] == 0


def test_repair_restore_triplet_holds():
    manifest = load_public()
    records = []
    for case_id in ("syn-missing-auth", "syn-clean", "syn-missing-auth-restored"):
        case = get_case(manifest, case_id)
        score = run_case(case_id)["score"]
        records.append({"case": case, "score": score})
    result = eval_scoring.evaluate_triplet(records)
    assert result["ok"] is True, result
    assert result["checks"] == {
        "complete": True,
        "broken_detected": True,
        "repaired_cleared": True,
        "restored_detected": True,
    }


def _renamed_clean_report(case: dict) -> dict:
    findings = []
    names = {"price_limit": "R-101", "authorization_required": "R-102",
             "subcontract_evidence": "R-103"}
    for expected in case["expected_findings"]:
        evidence = [
            {"role": e["side"], "file": "x.pdf", "page": e["page"],
             "snippet": e["quote"]}
            for e in expected["expected_evidence"]
        ]
        findings.append({
            "rule_id": names[expected["semantic_key"]],
            "kind": expected["kind"],
            "status": expected["expected_status"],
            "mandatory": expected["mandatory"],
            "reasons": list(expected["expected_reasons"]),
            "rule_evidence": [e for e in evidence if e["role"] == "rfp"],
            "bid_evidence": [e for e in evidence if e["role"] == "bid"],
            "details": {},
            "future_field": "ignored",
        })
    return {"status": "pass", "findings": findings, "rejected_evidence": [],
            "model": {"mode": "live", "model": "renamed-model"},
            "coverage": {"complete": True, "future_axis": {"scope": "full"}},
            "origin_fingerprint": "late-engine-field"}


def test_semantic_matching_across_variable_model_ids():
    case = get_case(load_public(), "syn-clean")
    score = eval_scoring.score_case(case, _renamed_clean_report(case))
    assert score["overall_match"] is True
    assert score["counts"] == {key: 0 for key in eval_scoring.COUNT_KEYS}
    methods = {f["match_method"] for f in score["findings"]}
    assert methods == {"kind_and_quote"}


def test_omission_under_incomplete_later_engine_is_missed_not_cleared():
    case = get_case(load_public(), "syn-omission-missing-auth")
    report = _renamed_clean_report(get_case(load_public(), "syn-clean"))
    # Later engine: same omission, but the report honestly says incomplete
    # and carries trailing fields the current engine does not have.
    report["status"] = "incomplete"
    report["findings"] = [f for f in report["findings"]
                          if f["rule_id"] != "R-102"]
    report["scope"] = {"axis": "input_scope", "state": "full"}
    report["run_id"] = "run-42"
    score = eval_scoring.score_case(case, report)
    assert score["counts"]["rules_missed"] == 1
    assert score["counts"]["false_clearance"] == 0
    assert score["counts"]["overall_false_clearance"] == 0
    assert score["counts"]["unknown"] == 1
    assert score["counts"]["fatal_exact_mismatches"] == 1


def test_runner_repeat_keeps_every_run_and_labels_fake(tmp_path):
    out = tmp_path / "results.json"
    rc = eval_runner.main([
        "--manifest", str(MANIFEST_PATH), "--case-id", "syn-clean",
        "--repeat", "2", "--out", str(out)])
    assert rc == 0
    results = json.loads(out.read_text(encoding="utf-8"))
    assert results["mode_kind"] == "fake-offline"
    assert "not a real model" in results["metric_scope"]
    assert [r["run_index"] for r in results["runs"]] == [0, 1]
    assert results["totals"]["runs"] == 2
    assert results["triplets"] == []
    expected_hash = eval_manifest.freeze_corpus(load_public(), ROOT)["corpus_hash"]
    assert results["corpus_hash"] == expected_hash


def test_runner_full_public_manifest_reports_known_counters(tmp_path):
    out = tmp_path / "results.json"
    rc = eval_runner.main([
        "--manifest", str(MANIFEST_PATH), "--out", str(out)])
    # Enforceable cases pass. The bad-evidence and scan negative
    # controls record their expected rejected evidence, so they are
    # not citation errors. The deliberate-omission canary is now
    # caught by the deterministic backstop, so it matches too while
    # staying in the diagnostic bucket.
    assert rc == 0
    results = json.loads(out.read_text(encoding="utf-8"))
    totals = results["totals"]
    assert totals["runs"] == 8
    assert totals["false_clearance"] == 0
    assert totals["overall_false_clearance"] == 0
    assert totals["rules_missed"] == 0
    assert totals["false_block"] == 0
    assert totals["bad_citations"] == 0
    assert totals["overall_mismatches"] == 0
    assert results["diagnostic_totals"]["runs"] == 1
    assert results["diagnostic_totals"]["false_clearance"] == 0
    assert results["diagnostic_totals"]["rules_missed"] == 0
    assert results["diagnostic_totals"]["overall_mismatches"] == 0
    assert results["enforceable_totals"]["runs"] == 7
    assert results["enforceable_totals"]["false_clearance"] == 0
    assert results["enforceable_totals"]["rules_missed"] == 0
    assert results["enforceable_totals"]["bad_citations"] == 0
    assert results["enforceable_totals"]["overall_mismatches"] == 0
    assert results["triplets"][0]["ok"] is True


def _external_freeze_fixture(tmp_path: pathlib.Path):
    corpus = tmp_path / "corpus"
    case_dir = corpus / "case1"
    case_dir.mkdir(parents=True)
    rfp = ROOT / "tests" / "fixtures" / "rfp.pdf"
    bid = ROOT / "tests" / "fixtures" / "bid_clean.pdf"
    (case_dir / "rfp.pdf").write_bytes(rfp.read_bytes())
    (case_dir / "bid.pdf").write_bytes(bid.read_bytes())
    manifest = {
        "schema": 1,
        "manifest_id": "local-freeze-test",
        "corpus": "external-private",
        "cases": [{
            "case_id": "local-case-1",
            "project_id": "local-project-1",
            "project_version": "v1",
            "split": "holdout",
            "case_kind": "standard",
            "repair_triplet": None,
            "documents": {
                "rfp": {"path": "case1/rfp.pdf", "pages": 5, "media": "text",
                        "doc_type": "full-rfp",
                        "sha256": eval_manifest.file_sha256(case_dir / "rfp.pdf")},
                "bid": {"path": "case1/bid.pdf", "pages": 4, "media": "text",
                        "doc_type": "synthetic-bid",
                        "sha256": eval_manifest.file_sha256(case_dir / "bid.pdf")},
            },
            "expected_status": "pass",
            "expected_findings": [{
                "semantic_key": "price_limit",
                "rule_id": None,
                "kind": "price_limit",
                "expected_status": "pass",
                "mandatory": True,
                "fatal": False,
                "expected_reasons": [],
                "expected_pages": {"rfp": 2, "bid": 2},
                "expected_evidence": [
                    {"side": "rfp", "page": 2, "quote": "最高限价：10万元/年"},
                    {"side": "bid", "page": 2, "quote": "投标总价：95000元/年"},
                ],
            }],
        }],
    }
    manifest_path = tmp_path / "manifest.private.json"
    manifest_path.write_text(json.dumps(manifest, ensure_ascii=False),
                             encoding="utf-8")
    return manifest_path, corpus, manifest


def test_freeze_only_external_manifest_without_provider(tmp_path, monkeypatch):
    monkeypatch.delenv("BIDGATE_MODEL_NAME", raising=False)
    monkeypatch.delenv("BIDGATE_MODEL_API_KEY", raising=False)

    def explode(*args, **kwargs):  # pragma: no cover - must never run
        raise AssertionError("freeze-only called a provider")

    monkeypatch.setattr(eval_runner.subprocess, "run", explode)
    manifest_path, corpus, manifest = _external_freeze_fixture(tmp_path)
    out = tmp_path / "freeze.json"
    rc = eval_runner.main([
        "--manifest", str(manifest_path), "--corpus-root", str(corpus),
        "--freeze-only", "--mode", "live", "--out", str(out)])
    assert rc == 0
    data = json.loads(out.read_text(encoding="utf-8"))
    assert data["mode"] == "freeze-only"
    assert data["documents_verified"] == 2
    assert data["physical_pages_verified"] == 2
    assert len(data["corpus_hash"]) == 64
    expected = eval_manifest.freeze_only(manifest, corpus)
    assert data["corpus_hash"] == expected["corpus_hash"]
    assert data["manifest_sha256"] == expected["manifest_sha256"]


def test_freeze_only_rejects_wrong_declared_pages(tmp_path):
    manifest_path, corpus, manifest = _external_freeze_fixture(tmp_path)
    manifest["cases"][0]["documents"]["bid"]["pages"] = 99
    with pytest.raises(eval_manifest.ManifestError, match="physical pages"):
        eval_manifest.freeze_only(manifest, corpus)
    manifest_path.write_text(json.dumps(manifest, ensure_ascii=False),
                             encoding="utf-8")
    rc = eval_runner.main([
        "--manifest", str(manifest_path), "--corpus-root", str(corpus),
        "--freeze-only"])
    assert rc == 2


def test_freeze_only_public_manifest_fingerprints_corpus(tmp_path):
    out = tmp_path / "freeze.json"
    rc = eval_runner.main([
        "--manifest", str(MANIFEST_PATH), "--freeze-only", "--out", str(out)])
    assert rc == 0
    data = json.loads(out.read_text(encoding="utf-8"))
    manifest = load_public()
    expected_docs = sum(
        2 + len(c["documents"].get("addenda", [])) for c in manifest["cases"])
    assert data["documents_verified"] == expected_docs
    frozen = eval_manifest.freeze_corpus(manifest, ROOT)
    assert data["corpus_hash"] == frozen["corpus_hash"]
    assert data["manifest_sha256"] == frozen["manifest_sha256"]


def _write_harness_report(reports_dir: pathlib.Path, case: dict,
                          run_index: int, *, mode_label: str = "harness",
                          source_sha: dict | None = None,
                          envelope: bool = False, tamper=None) -> pathlib.Path:
    """Local test stub: save one harness report exactly as documented."""
    docs = case["documents"]
    findings = []
    for expected in case["expected_findings"]:
        evidence = [
            {"role": e["side"],
             "file": pathlib.PurePosixPath(docs[e["side"]]["path"]).name,
             "page": e["page"], "snippet": e["quote"]}
            for e in expected["expected_evidence"]
        ]
        findings.append({
            "rule_id": expected.get("rule_id") or expected["semantic_key"],
            "kind": expected["kind"],
            "status": expected["expected_status"],
            "mandatory": expected["mandatory"],
            "reasons": list(expected["expected_reasons"]),
            "rule_evidence": [e for e in evidence if e["role"] == "rfp"],
            "bid_evidence": [e for e in evidence if e["role"] == "bid"],
        })
    report = {"status": case["expected_status"], "findings": findings,
              "rejected_evidence": [],
              "model": {"mode": "harness-stub", "model": "stub-model"}}
    if tamper is not None:
        tamper(report)
    labels = {
        "mode": mode_label,
        "case_id": case["case_id"],
        "run_index": run_index,
        "source_sha256": source_sha or {
            "rfp": docs["rfp"]["sha256"],
            "bid": docs["bid"]["sha256"],
            "addenda": [d["sha256"] for d in docs.get("addenda", [])],
        },
    }
    data = {**labels, "report": report} if envelope else {**report, **labels}
    path = reports_dir / case["case_id"] / f"run-{run_index}.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    return path


def test_harness_mode_scores_saved_reports_without_provider(tmp_path, monkeypatch):
    def explode(*args, **kwargs):  # pragma: no cover - must never run
        raise AssertionError("harness mode called a provider")

    monkeypatch.setattr(eval_runner.subprocess, "run", explode)
    monkeypatch.delenv("BIDGATE_MODEL_NAME", raising=False)
    monkeypatch.delenv("BIDGATE_MODEL_API_KEY", raising=False)
    case = get_case(load_public(), "syn-clean")
    reports = tmp_path / "reports"
    _write_harness_report(reports, case, 0)
    _write_harness_report(reports, case, 1, envelope=True)
    out = tmp_path / "harness-results.json"
    rc = eval_runner.main([
        "--manifest", str(MANIFEST_PATH), "--mode", "harness",
        "--reports-dir", str(reports), "--case-id", "syn-clean",
        "--repeat", "2", "--out", str(out)])
    assert rc == 0
    results = json.loads(out.read_text(encoding="utf-8"))
    assert results["mode_kind"] == "harness"
    assert [r["run_index"] for r in results["runs"]] == [0, 1]
    assert results["totals"]["runs"] == 2
    assert results["totals"] == {
        **{key: 0 for key in eval_scoring.COUNT_KEYS},
        "runs": 2, "overall_matches": 2, "overall_mismatches": 0}
    assert results["runs"][0]["report_file"].endswith("run-0.json")


def test_harness_mode_rejects_stale_source_sha(tmp_path):
    case = get_case(load_public(), "syn-clean")
    reports = tmp_path / "reports"
    _write_harness_report(reports, case, 0, source_sha={
        "rfp": case["documents"]["rfp"]["sha256"],
        "bid": "0" * 64, "addenda": []})
    out = tmp_path / "results.json"
    rc = eval_runner.main([
        "--manifest", str(MANIFEST_PATH), "--mode", "harness",
        "--reports-dir", str(reports), "--case-id", "syn-clean",
        "--out", str(out)])
    assert rc == 2
    results = json.loads(out.read_text(encoding="utf-8"))
    run = results["runs"][0]
    assert run["report"] is None
    assert run["score"]["counts"]["run_errors"] == 1
    assert "stale" in run["run_error"]


def test_harness_mode_rejects_wrong_mode_label_and_missing_file(tmp_path):
    case = get_case(load_public(), "syn-clean")
    for label, name in (("live", "wrong-mode"), (None, "missing")):
        reports = tmp_path / name / "reports"
        if label is not None:
            _write_harness_report(reports, case, 0, mode_label=label)
        out = tmp_path / name / "results.json"
        rc = eval_runner.main([
            "--manifest", str(MANIFEST_PATH), "--mode", "harness",
            "--reports-dir", str(reports), "--case-id", "syn-clean",
            "--out", str(out)])
        assert rc == 2, name
        results = json.loads(out.read_text(encoding="utf-8"))
        assert results["runs"][0]["score"]["counts"]["run_errors"] == 1


def test_harness_mode_requires_reports_dir():
    rc = eval_runner.main([
        "--manifest", str(MANIFEST_PATH), "--mode", "harness",
        "--case-id", "syn-clean"])
    assert rc == 2
    rc = eval_runner.main([
        "--manifest", str(MANIFEST_PATH), "--mode", "fake",
        "--reports-dir", "/tmp/reports", "--case-id", "syn-clean"])
    assert rc == 2


def test_harness_mode_uses_same_strict_scoring(tmp_path):
    case = get_case(load_public(), "syn-missing-auth")
    reports = tmp_path / "reports"

    def abbreviate(report):
        for finding in report["findings"]:
            if finding["rule_id"] == "authorization_required":
                finding["bid_evidence"][0]["snippet"] = "授权书"

    _write_harness_report(reports, case, 0, tamper=abbreviate)
    out = tmp_path / "results.json"
    rc = eval_runner.main([
        "--manifest", str(MANIFEST_PATH), "--mode", "harness",
        "--reports-dir", str(reports), "--case-id", "syn-missing-auth",
        "--out", str(out)])
    assert rc == 1
    results = json.loads(out.read_text(encoding="utf-8"))
    counts = results["runs"][0]["score"]["counts"]
    assert counts["bad_citations"] == 1
    assert counts["fatal_exact_mismatches"] == 1


def test_live_mode_without_credentials_makes_no_call(monkeypatch):
    monkeypatch.delenv("BIDGATE_MODEL_NAME", raising=False)
    monkeypatch.delenv("BIDGATE_MODEL_API_KEY", raising=False)

    def explode(*args, **kwargs):  # pragma: no cover - must never run
        raise AssertionError("live mode called a provider")

    monkeypatch.setattr(eval_runner.subprocess, "run", explode)
    rc = eval_runner.main([
        "--manifest", str(MANIFEST_PATH), "--mode", "live",
        "--case-id", "syn-clean"])
    assert rc == 2


def test_live_env_preserves_single_model_configuration():
    base = {"BIDGATE_MODEL_NAME": "one-model", "BIDGATE_MODEL_API_KEY": "key",
            "BIDGATE_MODEL_BASE_URL": "https://example.invalid/v1",
            "BIDGATE_FAKE_MODEL_FILE": "/tmp/fake.json"}
    env = eval_runner.build_env("live", None, ROOT, base_env=base)
    assert env["BIDGATE_MODEL_MODE"] == "live"
    assert env["BIDGATE_MODEL_NAME"] == "one-model"
    assert env["BIDGATE_MODEL_API_KEY"] == "key"
    assert env["BIDGATE_MODEL_BASE_URL"] == "https://example.invalid/v1"
    assert "BIDGATE_FAKE_MODEL_FILE" not in env
    fake_env = eval_runner.build_env("fake", ROOT / "fake.json", ROOT, base_env=base)
    assert "BIDGATE_MODEL_NAME" not in fake_env
    assert fake_env["BIDGATE_FAKE_MODEL_FILE"] == str(ROOT / "fake.json")


def test_markdown_pagination():
    source = (ROOT / "tests" / "fixtures" / "source" / "bid_clean.md") \
        .read_text(encoding="utf-8")
    pages = typecraft_synth.parse_markdown(source)
    titles = [title for title, _ in pages]
    assert "投标文件封面" in titles
    assert "开标一览表" in titles
    assert any("投标总价：95000元/年" in line for _, lines in pages for line in lines)


def test_typecraft_missing_gives_clear_error(tmp_path, monkeypatch):
    # Discovery finds nothing in an isolated directory, even when the
    # real checkout has tools/TypeCraft.
    monkeypatch.delenv("BIDGATE_TYPECRAFT_DIR", raising=False)
    monkeypatch.chdir(tmp_path)
    with pytest.raises(FileNotFoundError, match="TypeCraft not found"):
        typecraft_synth.find_typecraft(None, tmp_path)


def test_explicit_invalid_typecraft_path_refuses_fallback(tmp_path, monkeypatch):
    fake_repo = tmp_path / "repo"
    repo_cli = fake_repo / "tools" / "TypeCraft" / "cli.py"
    repo_cli.parent.mkdir(parents=True)
    repo_cli.write_text("# stub\n", encoding="utf-8")
    valid = tmp_path / "valid-typecraft"
    valid.mkdir()
    (valid / "cli.py").write_text("# stub\n", encoding="utf-8")

    monkeypatch.delenv("BIDGATE_TYPECRAFT_DIR", raising=False)
    assert typecraft_synth.find_typecraft(valid, fake_repo) == valid.resolve()
    with pytest.raises(FileNotFoundError, match="nonexistent-typecraft-dir"):
        typecraft_synth.find_typecraft("/nonexistent-typecraft-dir", fake_repo)

    monkeypatch.setenv("BIDGATE_TYPECRAFT_DIR", "/nonexistent-env-typecraft")
    with pytest.raises(FileNotFoundError, match="nonexistent-env-typecraft"):
        typecraft_synth.find_typecraft(None, fake_repo)


def test_render_pdf_from_markdown_without_typecraft(tmp_path):
    pytest.importorskip("reportlab")
    source = tmp_path / "bid.md"
    source.write_text("## 第一页\n\n价格行。\n\n## 第二页\n\n声明行。\n",
                      encoding="utf-8")
    try:
        info = typecraft_synth.render_pdf_from_markdown(source, tmp_path / "bid.pdf")
    except FileNotFoundError as exc:  # no CJK font on this machine
        pytest.skip(str(exc))
    assert info["pages"] == 2
    assert (tmp_path / "bid.pdf").stat().st_size > 0


def test_paired_synthesis_when_typecraft_present(tmp_path):
    try:
        typecraft_dir = typecraft_synth.find_typecraft(None, ROOT)
    except FileNotFoundError:
        pytest.skip("TypeCraft not installed in this checkout")
    pytest.importorskip("reportlab")
    source = tmp_path / "bid.md"
    source.write_text("## 第一页\n\n投标总价：95000元/年\n", encoding="utf-8")
    try:
        result = typecraft_synth.synthesize(
            source, tmp_path / "out", typecraft=typecraft_dir, repo_root=ROOT)
    except FileNotFoundError as exc:
        pytest.skip(str(exc))
    assert pathlib.Path(result["docx"]).stat().st_size > 0
    assert pathlib.Path(result["pdf"]).stat().st_size > 0
