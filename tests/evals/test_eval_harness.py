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


def test_bad_evidence_flagged_as_bad_citation_not_pass():
    score = run_case("syn-bad-evidence")["score"]
    assert score["actual_status"] == "incomplete"
    assert score["overall_match"] is True
    assert score["counts"]["bad_citations"] == 1
    assert finding_for(score, "price_limit")["citation_problems"]


def test_scan_case_incomplete_and_never_cleared():
    score = run_case("syn-scan-unreadable")["score"]
    assert score["actual_status"] == "incomplete"
    assert score["counts"]["false_clearance"] == 0
    assert finding_for(score, "authorization_required")["actual_status"] == "unknown"


def test_deliberate_omission_is_false_clearance_on_current_engine():
    score = run_case("syn-omission-missing-auth")["score"]
    assert score["actual_status"] == "pass"  # current engine clears it
    assert score["overall_match"] is False
    assert score["counts"]["rules_missed"] == 1
    assert score["counts"]["false_clearance"] == 1
    assert score["counts"]["fatal_exact_mismatches"] == 1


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
    assert rc == 1  # deliberate omission + flagged citations are mismatches
    results = json.loads(out.read_text(encoding="utf-8"))
    totals = results["totals"]
    assert totals["runs"] == 8
    assert totals["false_clearance"] == 1
    assert totals["rules_missed"] == 1
    assert totals["false_block"] == 0
    assert totals["bad_citations"] == 2
    assert results["triplets"][0]["ok"] is True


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


def test_typecraft_missing_gives_clear_error():
    with pytest.raises(FileNotFoundError, match="TypeCraft not found"):
        typecraft_synth.find_typecraft("/nonexistent-typecraft-dir", ROOT)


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
