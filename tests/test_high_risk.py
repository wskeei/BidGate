"""PR3 high-risk tests on committed synthetic PDFs (tests/fixtures/high_risk).

Covers: (1) deterministic backstop for table-footnote and cross-page
material clauses, independent of a missing model rule; (2) explicit
addendum supersession only with compatible-scope proof; (3) scanned-image
candidates that stay unknown without supporting text or a bound
confirmation, with an explicit bounded crop API.
"""
from __future__ import annotations

import copy
import hashlib
import json
import pathlib
import urllib.request
from datetime import date

import pytest

from bidgate import checks
from bidgate.grounding import ground, ground_all
from bidgate.model import FakeFileAdapter, ModelError, create_adapter
from bidgate.models import (
    EvidenceRef,
    Fact,
    ImageFieldConfirmation,
    NormalizedBBox,
    Rule,
    parse_rule,
)
from bidgate.pdfdoc import load_pdf, pdf_sha256, render_page_crop_png
from bidgate.risks import (
    assess_image_candidate,
    assess_scope_compatibility,
    crop_candidate_from_report,
    detect_explicit_replacements,
    get_candidate_crop,
    incorporate_backstop,
    parse_image_candidates,
    promoted_material_fact,
    resolve_supersession,
    scan_high_risk_backstop,
    semantic_split_conflicts,
    write_candidate_crop_from_report,
)

FIX = pathlib.Path(__file__).parent / "fixtures" / "high_risk"
RFP = FIX / "rfp_high_risk.pdf"


def load(name: str, role: str = "rfp", label: str | None = None):
    return load_pdf(FIX / name, role, label or name.replace(".pdf", ""))


def backstop_instances(doc=None):
    doc = doc or load("rfp_high_risk.pdf", "rfp", "rfp")
    extraction = scan_high_risk_backstop(doc)
    return doc, extraction, [(r, doc) for r in extraction.rules]


def evaluate_with(rules, facts_with_docs, conflict_ids=frozenset()):
    rejected: list[dict] = []
    grounded_rules = ground_all(
        [(r, d) for r, d in rules], rejected, "rule") if rules else {}
    grounded_facts = ground_all(facts_with_docs, rejected, "fact") \
        if facts_with_docs else {}
    unique_rules = []
    seen = set()
    for rule, _doc in rules:
        if rule.id not in seen:
            seen.add(rule.id)
            unique_rules.append(rule)
    findings = checks.evaluate(
        unique_rules, [f for f, _d in facts_with_docs],
        grounded_rules, grounded_facts, frozenset(conflict_ids))
    return findings, rejected


def finding(findings, rule_id):
    matches = [f for f in findings if f.rule_id == rule_id]
    assert len(matches) == 1, f"expected one {rule_id}, got {matches}"
    return matches[0]


def bid_missing_auth_fact(bid_doc):
    return Fact(
        id="auth_fact", kind="material_presence",
        material_key="authorization_letter", present=False,
        exception_applies=False,
        evidence=(EvidenceRef("bid", 2, "授权书：未提供"),)), bid_doc


# ---------------------------------------------------------------------------
# (1) Backstop: table footnote, cross-page condition, ambiguity, conflict
# ---------------------------------------------------------------------------


def test_backstop_finds_table_and_footnote_authorization_clause():
    doc, extraction, _instances = backstop_instances()
    auth = {r.id: r for r in extraction.rules}["authorization_required"]
    assert auth.kind == "required_material"
    assert auth.material_key == "authorization_letter"
    assert auth.exception_key == "legal_representative_participation"
    pages = [e.page for e in auth.evidence]
    assert pages == [2, 2, 3]
    snippets = " ".join(e.snippet for e in auth.evidence)
    assert "投标文件必须包含授权书扫描件" in snippets  # table row, page 2
    assert "注：授权书须随投标文件一并提供" in snippets  # footnote, page 2
    assert "法定代表人参加投标的，无需提供授权书" in snippets  # exception, p3
    assert extraction.conflict_rule_ids == frozenset()


def test_backstop_finds_cross_page_conditional_subcontract_clause():
    _doc, extraction, _instances = backstop_instances()
    sub = {r.id: r for r in extraction.rules}["subcontract_evidence"]
    assert sub.kind == "conditional_material"
    assert sub.condition_key == "bid_declares_subcontracting"
    assert [e.page for e in sub.evidence] == [4, 5]
    assert "拟分包的" in sub.evidence[0].snippet
    assert "须提供分包承担主体的资质等级证明" in sub.evidence[1].snippet


def test_backstop_finds_table_qualification_certificate_row():
    _doc, extraction, _instances = backstop_instances()
    cert = {r.id: r for r in extraction.rules}["qualification_certificate_required"]
    assert cert.material_key == "qualification_certificate"
    assert [e.page for e in cert.evidence] == [2]


def test_backstop_fails_missing_auth_without_any_model_rule():
    _doc, extraction, _instances = backstop_instances()
    merge = incorporate_backstop([], [_doc])
    assert "authorization_required" in {r.id for r in merge.rules}
    bid = load("bid_high_risk_missing.pdf", "bid", "bid")
    findings, rejected = evaluate_with(
        merge.instances, [bid_missing_auth_fact(bid)],
        merge.conflict_rule_ids | extraction.conflict_rule_ids)
    assert rejected == []
    auth = finding(findings, "authorization_required")
    assert auth.status == "fail"
    assert auth.reasons == ["missing_required_material"]
    assert [e["page"] for e in auth.rule_evidence] == [2, 2, 3]
    assert auth.bid_evidence[0]["page"] == 2
    assert auth.rule_evidence[0]["source_sha256"] == _doc.sha256
    assert auth.rule_evidence[0]["source_label"] == "rfp"


def test_backstop_clean_bid_passes_auth():
    _doc, _extraction, _instances = backstop_instances()
    merge = incorporate_backstop([], [_doc])
    bid = load("bid_high_risk_clean.pdf", "bid", "bid")
    fact = Fact(id="auth_fact", kind="material_presence",
                material_key="authorization_letter", present=True,
                exception_applies=False,
                evidence=(EvidenceRef("bid", 2, "授权书"),))
    findings, rejected = evaluate_with(merge.instances, [(fact, bid)])
    assert rejected == []
    assert finding(findings, "authorization_required").status == "pass"


def test_backstop_merges_equal_model_rule_and_unions_evidence():
    doc, _extraction, _instances = backstop_instances()
    model_rule = Rule(
        id="authorization_required", kind="required_material", mandatory=True,
        material_key="authorization_letter",
        exception_key="legal_representative_participation",
        evidence=(EvidenceRef("rfp", 2, "| 授权书 | 投标文件必须包含授权书扫描件 |"),))
    merge = incorporate_backstop([(model_rule, doc)], [doc])
    assert merge.conflict_rule_ids == frozenset()
    assert [r.id for r in merge.rules].count("authorization_required") == 1
    bid = load("bid_high_risk_missing.pdf", "bid", "bid")
    findings, _rej = evaluate_with(
        merge.instances, [bid_missing_auth_fact(bid)])
    auth = finding(findings, "authorization_required")
    assert auth.status == "fail"
    assert {e["page"] for e in auth.rule_evidence} == {2, 3}


def test_backstop_model_disagreement_stays_unknown_with_both_citations():
    doc, _extraction, _instances = backstop_instances()
    model_rule = Rule(
        id="authorization_required", kind="required_material", mandatory=False,
        material_key="authorization_letter", exception_key=None,
        evidence=(EvidenceRef("rfp", 2, "| 授权书 | 投标文件必须包含授权书扫描件 |"),))
    merge = incorporate_backstop([(model_rule, doc)], [doc])
    assert "authorization_required" in merge.conflict_rule_ids
    assert any(d.code == "backstop_model_rule_conflict"
               for d in merge.diagnostics)
    bid = load("bid_high_risk_missing.pdf", "bid", "bid")
    findings, _rej = evaluate_with(
        merge.instances, [bid_missing_auth_fact(bid)],
        merge.conflict_rule_ids)
    auth = finding(findings, "authorization_required")
    assert auth.status == "unknown"
    assert auth.reasons == ["conflicting_rule_definition"]
    assert {e["page"] for e in auth.rule_evidence} == {2, 3}


def test_contradictory_clauses_stay_unknown_and_keep_both_citations():
    doc = load("rfp_conflicting_auth.pdf", "rfp", "rfp")
    extraction = scan_high_risk_backstop(doc)
    assert extraction.conflict_rule_ids == {"authorization_required"}
    diag = extraction.diagnostics[0]
    assert diag.code == "contradictory_high_risk_clauses"
    assert {s["page"] for s in diag.sources} == {2, 3}
    assert all(s["sha256"] == doc.sha256 for s in diag.sources)
    bid = load("bid_high_risk_missing.pdf", "bid", "bid")
    findings, _rej = evaluate_with(
        [(r, doc) for r in extraction.rules], [bid_missing_auth_fact(bid)],
        extraction.conflict_rule_ids)
    auth = finding(findings, "authorization_required")
    assert auth.status == "unknown"
    assert {e["page"] for e in auth.rule_evidence} == {2, 3}


def test_ambiguous_alternative_across_pages_yields_no_rule_and_unknown_diag():
    doc = load("rfp_ambiguous_alt.pdf", "rfp", "rfp")
    extraction = scan_high_risk_backstop(doc)
    assert all(r.material_key != "authorization_letter"
               for r in extraction.rules)
    diag = extraction.diagnostics[0]
    assert diag.code == "ambiguous_alternative_material"
    assert {s["page"] for s in diag.sources} == {2, 3}
    assert diag.action  # actionable next step is present


def test_backstop_rejects_bid_role_document():
    bid = load("bid_high_risk_clean.pdf", "bid", "bid")
    extraction = scan_high_risk_backstop(bid)
    assert extraction.rules == ()
    assert extraction.diagnostics[0].code == "backstop_unsupported_role"


def test_unsupported_waiver_condition_conflicts_instead_of_failing():
    from bidgate.pdfdoc import PageInfo, PdfDoc

    base = load("rfp_high_risk.pdf", "rfp", "rfp")
    doc = PdfDoc(role="rfp", label="synthetic", path=base.path, sha256=base.sha256,
                 pages=(
                     PageInfo(1, "投标文件必须包含授权书扫描件。", ""),
                     PageInfo(2, "如母公司参加投标时，无需提供授权书。", ""),
                 ))
    # Normalize like load_pdf does (grounding uses normalized text).
    from bidgate.pdfdoc import normalize_text

    doc = PdfDoc(role="rfp", label="synthetic", path=base.path,
                 sha256=base.sha256,
                 pages=tuple(
                     PageInfo(p.page, p.text, normalize_text(p.text))
                     for p in doc.pages))
    extraction = scan_high_risk_backstop(doc)
    assert "authorization_required" in extraction.conflict_rule_ids
    assert any(d.code == "ambiguous_waiver_condition"
               for d in extraction.diagnostics)


def test_grounding_adds_exact_source_keys_and_pdf_hash_is_real():
    doc = load("rfp_high_risk.pdf", "rfp", "rfp")
    expected = hashlib.sha256(RFP.read_bytes()).hexdigest()
    assert doc.sha256 == expected == pdf_sha256(RFP)
    hit = ground(EvidenceRef("rfp", 2, "须提供资质证书"), doc)
    assert hit is not None
    assert hit["file"] == "rfp_high_risk.pdf"
    assert hit["source_label"] == "rfp"
    assert hit["source_sha256"] == expected
    assert hit["page"] == 2


# ---------------------------------------------------------------------------
# (2) Explicit supersession with compatible-scope proof
# ---------------------------------------------------------------------------


def _main_instances():
    doc, extraction, instances = backstop_instances()
    return doc, extraction, instances


def _resolve(addendum_name):
    main, _extraction, instances = _main_instances()
    addendum = load(addendum_name, "rfp", "addendum1")
    claims = detect_explicit_replacements(
        addendum, main, main_rules=[r for r, _d in instances])
    return main, addendum, instances, claims, resolve_supersession(
        instances, claims, main, {"addendum1": addendum})


def test_scope_compatible_shared_project_code():
    main, _e, _i = _main_instances()
    addendum = load("rfp_addendum_supersede_auth.pdf", "rfp", "addendum1")
    scope = assess_scope_compatibility(main, addendum)
    assert scope.status == "compatible"
    assert "project_code" in scope.shared_fields
    assert scope.conflicting_fields == ()


def test_scope_shared_date_alone_is_not_proof():
    main, _e, _i = _main_instances()  # main p1 carries the same synthetic date
    addendum = load("rfp_addendum_date_only.pdf", "rfp", "addendum1")
    scope = assess_scope_compatibility(main, addendum)
    assert scope.status == "unknown"
    assert scope.shared_fields == ()
    # The shared date exists in both page texts but is never a scope token:
    # only project/name/code/lot evidence lines enter scope.sources.
    assert all("2026年01月15日" not in s["snippet"] for s in scope.sources)


def test_scope_conflicting_project_is_incompatible():
    main, _e, _i = _main_instances()
    addendum = load("rfp_addendum_conflict_scope.pdf", "rfp", "addendum1")
    scope = assess_scope_compatibility(main, addendum)
    assert scope.status == "incompatible"
    assert {"project_name", "project_code", "lot"} <= set(
        scope.conflicting_fields)


def test_explicit_supersession_applied_waives_original_requirement():
    _main, addendum, _instances, claims, resolution = _resolve(
        "rfp_addendum_supersede_auth.pdf")
    assert len(claims) == 1
    assert claims[0].replacement_rule.kind == "waived_material"
    assert resolution.conflict_rule_ids == frozenset()
    record = resolution.records[0]
    assert record.status == "applied"
    assert record.reason == "explicit_replacement_applied"
    bid = load("bid_high_risk_missing.pdf", "bid", "bid")
    findings, rejected = evaluate_with(
        resolution.instances, [bid_missing_auth_fact(bid)],
        resolution.conflict_rule_ids)
    assert rejected == []
    auth = finding(findings, "authorization_required")
    assert auth.status == "not_applicable"
    assert auth.reasons == ["material_waived_by_explicit_replacement"]
    # Only the addendum instance grounds the applied rule.
    assert {e["source_label"] for e in auth.rule_evidence} == {"addendum1"}
    assert auth.rule_evidence[0]["source_sha256"] == addendum.sha256
    # Both citations survive in the resolution record.
    assert {s["label"] for s in record.original_sources} == {"rfp"}
    assert {s["label"] for s in record.replacement_sources} >= {"addendum1", "rfp"}


def test_conflicting_scope_supersession_stays_unknown_with_both_citations():
    _main, _addendum, _instances, _claims, resolution = _resolve(
        "rfp_addendum_conflict_scope.pdf")
    assert resolution.records[0].status == "unknown"
    assert resolution.records[0].reason == "scope_incompatible"
    assert "authorization_required" in resolution.conflict_rule_ids
    assert {r.kind for r in resolution.rules
            if r.id == "authorization_required"} == {"required_material"}
    bid = load("bid_high_risk_missing.pdf", "bid", "bid")
    findings, _rej = evaluate_with(
        resolution.instances, [bid_missing_auth_fact(bid)],
        resolution.conflict_rule_ids)
    auth = finding(findings, "authorization_required")
    assert auth.status == "unknown"
    assert auth.reasons == ["conflicting_rule_definition"]
    assert {e["source_label"] for e in auth.rule_evidence} == {"rfp", "addendum1"}
    citations = resolution.citations_by_rule["authorization_required"]
    assert {s["label"] for s in citations} == {"rfp", "addendum1"}


def test_date_only_scope_supersession_stays_unknown():
    _main, _addendum, _instances, _claims, resolution = _resolve(
        "rfp_addendum_date_only.pdf")
    assert resolution.records[0].status == "unknown"
    assert resolution.records[0].reason == "scope_unproven"
    assert "authorization_required" in resolution.conflict_rule_ids


def test_no_explicit_pattern_no_claim_despite_later_document():
    main, _e, _i = _main_instances()
    addendum = load("rfp_addendum_date_only.pdf", "rfp", "addendum1")
    # The main document itself contains no supersession verb: a later or
    # same-date document alone never creates a claim (see date-only test).
    assert detect_explicit_replacements(main, main) == ()
    assert detect_explicit_replacements(addendum, main)  # sanity: pattern hits


def test_model_generated_waived_material_never_clears_by_itself():
    doc = load("rfp_conflicting_auth.pdf", "rfp", "rfp")
    raw_rule = {
        "id": "authorization_required", "kind": "waived_material",
        "mandatory": False, "material_key": "authorization_letter",
        "waiver_basis": "explicit_addendum_replacement:forged",
        "evidence": [{"role": "rfp", "page": 3,
                      "snippet": "本项目无需提供授权书，提供身份证明即可。"}],
    }
    parsed = parse_rule(copy.deepcopy(raw_rule))
    assert parsed.waiver_basis is None  # model-supplied basis is ignored
    findings, _rej = evaluate_with([(parsed, doc)], [])
    waived = finding(findings, "authorization_required")
    assert waived.status == "unknown"
    assert waived.reasons == [
        "waived_material_requires_explicit_addendum_replacement"]


def test_scope_owner_injected_proof_is_the_only_scope_source_when_supplied():
    main, _e, _i = _main_instances()
    compatible = assess_scope_compatibility(
        main, load("rfp_addendum_supersede_auth.pdf", "rfp", "addendum1"))
    date_only = load("rfp_addendum_date_only.pdf", "rfp", "addendum1")
    claims = detect_explicit_replacements(
        date_only, main, scope_assessment=compatible)
    assert claims and claims[0].scope is compatible


def test_supersession_target_not_found_is_diagnostic_not_silent():
    main, _e, instances = _main_instances()
    addendum = load("rfp_addendum_supersede_auth.pdf", "rfp", "addendum1")
    claims = detect_explicit_replacements(addendum, main)
    only_cert = [(r, d) for r, d in instances
                 if r.material_key == "qualification_certificate"]
    resolution = resolve_supersession(
        only_cert, claims, main, {"addendum1": addendum})
    assert resolution.records == ()
    assert any(d.code == "supersession_target_not_found"
               for d in resolution.diagnostics)


def test_waived_material_kind_parses_at_boundary():
    rule = parse_rule({
        "id": "authorization_required", "kind": "waived_material",
        "mandatory": False, "material_key": "authorization_letter",
        "evidence": [{"role": "rfp", "page": 1, "snippet": "无需提供授权书"}]})
    assert rule.kind == "waived_material"


# ---------------------------------------------------------------------------
# (3) Scanned-image candidates
# ---------------------------------------------------------------------------


def raw_candidate(**overrides):
    raw = {
        "id": "auth_img_1",
        "material_key": "authorization_letter",
        "page": 3,
        "bbox": {"x0": 0.05, "y0": 0.05, "x1": 0.95, "y1": 0.40},
        "apparent_fields": {
            "document_type": "授权书",
            "entity_name": "虚构测试员甲",
            "expiry_date": "2027-12-31",
            "lot": "第一标段",
            "readable": True,
            "apparent_seal_present": True,
            "apparent_signature_present": True,
        },
    }
    raw.update(overrides)
    return raw


def scan_doc():
    return load("bid_scan_auth.pdf", "bid", "bid")


def supporting_instances(doc):
    return [
        (EvidenceRef("bid", 2, "授权代表：虚构测试员甲"), doc),
        (EvidenceRef("bid", 2, "授权书有效期至：2027-12-31"), doc),
        (EvidenceRef("bid", 2, "标段：第一标段"), doc),
    ]


def parsed_candidate(doc=None, **overrides):
    doc = doc or scan_doc()
    candidates, diagnostics = parse_image_candidates(
        [raw_candidate(**overrides)], doc)
    assert diagnostics == ()
    assert len(candidates) == 1
    return candidates[0]


def test_candidate_alone_stays_unknown_fields_reported_separately():
    doc = scan_doc()
    candidate = parsed_candidate(doc)
    assert candidate.source_sha256 == doc.sha256
    assert candidate.source_label == "bid"
    assert candidate.source_file == "bid_scan_auth.pdf"
    assessment = assess_image_candidate(candidate, doc, as_of=date(2026, 1, 1))
    assert assessment.status == "unknown"
    assert assessment.promotion_status == "not_promoted"
    assert assessment.field_status("entity_name") == "unknown"
    assert assessment.field_status("expiry_date") == "unknown"
    payload = assessment.to_dict()
    assert payload["readable"] is True
    assert payload["entity_status"] == "unknown"
    assert payload["expiry_status"] == "unknown"
    assert payload["source"]["sha256"] == doc.sha256
    assert payload["source"]["page"] == 3
    assert payload["source"]["bbox"]["x0"] == 0.05
    assert payload["seal_signature_appearance"] == {
        "apparent_seal_present": True,
        "apparent_signature_present": True,
        "validity": "not_determined_out_of_scope",
    }
    # No image bytes by default; crop is explicit-request only.
    encoded = json.dumps(payload, ensure_ascii=False)
    assert "\x89PNG" not in encoded
    assert payload["crop"]["crop_png_sha256"] is None
    assert promoted_material_fact(assessment, candidate) is None


def test_candidate_supporting_text_promotes_fields_and_fact_passes():
    doc = scan_doc()
    candidate = parsed_candidate(doc)
    assessment = assess_image_candidate(
        candidate, doc, supporting_instances=supporting_instances(doc),
        as_of=date(2026, 1, 1))
    assert assessment.promotion_status == "promoted"
    for name in ("document_type", "entity_name", "expiry_date", "lot"):
        assert assessment.fields[name]["status"] == "promoted", name
        assert assessment.fields[name]["basis"] == "supporting_text", name
    fact = promoted_material_fact(assessment, candidate)
    assert fact is not None
    assert fact.present is True
    assert fact.material_key == "authorization_letter"
    # End to end: backstop rule + promoted fact passes the material check.
    _main, _extraction, instances = backstop_instances()
    auth_instances = [(r, d) for r, d in instances
                      if r.id == "authorization_required"]
    findings, rejected = evaluate_with(auth_instances, [(fact, doc)])
    assert rejected == []
    assert finding(findings, "authorization_required").status == "pass"


def test_candidate_no_reference_date_expiry_cannot_clear():
    doc = scan_doc()
    candidate = parsed_candidate(doc)
    assessment = assess_image_candidate(
        candidate, doc, supporting_instances=supporting_instances(doc))
    # Entity/document fields promote on supporting text, expiry does not
    # clear without a caller reference date, and no fact is issued.
    assert assessment.fields["entity_name"]["status"] == "promoted"
    assert assessment.fields["expiry_date"]["status"] == "unknown"
    assert "expiry_not_evaluated_no_reference_date" in \
        assessment.fields["expiry_date"]["reasons"]
    assert promoted_material_fact(assessment, candidate) is None


def test_candidate_expired_never_promotes_even_when_supported():
    doc = scan_doc()
    candidate = parsed_candidate(doc)
    assessment = assess_image_candidate(
        candidate, doc, supporting_instances=supporting_instances(doc),
        as_of=date(2028, 1, 1))
    assert assessment.fields["expiry_date"]["status"] == "expired"
    assert assessment.fields["entity_name"]["status"] == "promoted"
    assert any(d.code == "image_field_expired"
               for d in assessment.diagnostics)
    assert promoted_material_fact(assessment, candidate) is None


def test_candidate_confirmation_promotes_only_exact_bound_field():
    doc = scan_doc()
    candidate = parsed_candidate(doc)
    good = ImageFieldConfirmation(
        source_sha256=doc.sha256, source_label="bid", page=3,
        bbox=candidate.bbox, field="entity_name", value="虚构测试员甲")
    assessment = assess_image_candidate(
        candidate, doc, confirmations=[good], as_of=date(2026, 1, 1))
    assert assessment.fields["entity_name"]["status"] == "promoted"
    assert assessment.fields["entity_name"]["basis"] == "human_confirmation"
    assert assessment.fields["document_type"]["status"] == "unknown"
    assert assessment.fields["expiry_date"]["status"] == "unknown"
    assert promoted_material_fact(assessment, candidate) is None


def test_candidate_wrong_confirmation_value_conflicts_and_wrong_hash_ignored():
    doc = scan_doc()
    candidate = parsed_candidate(doc)
    wrong_value = ImageFieldConfirmation(
        source_sha256=doc.sha256, source_label="bid", page=3,
        bbox=candidate.bbox, field="entity_name", value="另一虚构人员")
    assessment = assess_image_candidate(
        candidate, doc, confirmations=[wrong_value], as_of=date(2026, 1, 1))
    assert assessment.fields["entity_name"]["status"] == "conflict"
    wrong_hash = ImageFieldConfirmation(
        source_sha256="0" * 64, source_label="bid", page=3,
        bbox=candidate.bbox, field="entity_name", value="虚构测试员甲")
    assessment2 = assess_image_candidate(
        candidate, doc, confirmations=[wrong_hash], as_of=date(2026, 1, 1))
    assert assessment2.fields["entity_name"]["status"] == "unknown"


def test_candidate_unreadable_reported_separately_from_promoted_fields():
    doc = scan_doc()
    raw = raw_candidate()
    raw["apparent_fields"] = {**raw["apparent_fields"], "readable": None}
    candidate = parsed_candidate(doc, apparent_fields=raw["apparent_fields"])
    assessment = assess_image_candidate(
        candidate, doc, supporting_instances=supporting_instances(doc),
        as_of=date(2026, 1, 1))
    assert assessment.to_dict()["readable"] is None
    assert any(d.code == "image_readability_unknown"
               for d in assessment.diagnostics)
    assert assessment.fields["entity_name"]["status"] == "promoted"


@pytest.mark.parametrize("bad_expiry", ["2027-13-40", "明年", "2027/12/31", 20271231])
def test_guessed_or_invalid_expiry_never_clears(bad_expiry):
    doc = scan_doc()
    raw = raw_candidate()
    raw["apparent_fields"] = {**raw["apparent_fields"],
                              "expiry_date": bad_expiry}
    candidates, diagnostics = parse_image_candidates([raw], doc)
    assert candidates == ()  # guessed/invalid date drops the candidate
    assert any(d.code == "invalid_or_guessed_expiry_date" for d in diagnostics)


@pytest.mark.parametrize("mutate,code", [
    (lambda r: r.update(bbox={"x0": 0.5, "y0": 0.1, "x1": 1.5, "y1": 0.4}),
     "invalid_candidate_bbox"),
    (lambda r: r.update(page=99), "candidate_page_out_of_range"),
    (lambda r: r.update(source_sha256="0" * 64),
     "candidate_source_hash_mismatch"),
    (lambda r: r.update(source_label="rfp"), "candidate_source_label_mismatch"),
    (lambda r: r.update(path="/etc/passwd"),
     "unsafe_or_unknown_candidate_field"),
    (lambda r: r.update(url="https://example.invalid/x.png"),
     "unsafe_or_unknown_candidate_field"),
    (lambda r: r["apparent_fields"].update(electronic_signature_valid=True),
     "unsafe_or_unknown_candidate_field"),
    (lambda r: r.update(role="rfp"), "candidate_role_mismatch"),
])
def test_malformed_or_malicious_candidates_are_dropped(mutate, code):
    doc = scan_doc()
    raw = copy.deepcopy(raw_candidate())
    mutate(raw)
    candidates, diagnostics = parse_image_candidates([raw], doc)
    assert candidates == ()
    assert any(d.code == code for d in diagnostics), diagnostics


def test_candidate_batch_survives_one_bad_entry():
    doc = scan_doc()
    good = raw_candidate()
    bad = raw_candidate(id="bad")
    bad["page"] = 42
    candidates, diagnostics = parse_image_candidates([bad, good, "junk"], doc)
    assert [c.id for c in candidates] == ["auth_img_1"]
    assert len(diagnostics) == 2


def test_crop_is_explicit_reproducible_and_bounded():
    doc = scan_doc()
    candidate = parsed_candidate(doc)
    first = get_candidate_crop(candidate, doc)
    second = get_candidate_crop(candidate, doc)
    assert first.png_bytes == second.png_bytes
    assert first.png_bytes.startswith(b"\x89PNG\r\n\x1a\n")
    assert first.params["source_sha256"] == doc.sha256
    assert first.params["page"] == 3
    from PIL import Image
    import io

    with Image.open(io.BytesIO(first.png_bytes)) as img:
        width, height = img.size
    assert 0 < width <= 2400 and 0 < height <= 2400
    # A shifted region yields a different reproducible crop.
    shifted = render_page_crop_png(
        doc.path, 3, {"x0": 0.05, "y0": 0.45, "x1": 0.95, "y1": 0.80})
    assert shifted != first.png_bytes


def test_crop_refuses_unverified_source_and_bad_params():
    doc = scan_doc()
    candidate = parsed_candidate(doc)
    other = load("bid_high_risk_clean.pdf", "bid", "bid")
    with pytest.raises(ValueError, match="candidate_source_hash_mismatch"):
        get_candidate_crop(candidate, other)
    with pytest.raises(ValueError):
        NormalizedBBox(0.0, 0.0, 1.2, 0.5)
    with pytest.raises(ValueError):
        NormalizedBBox(0.5, 0.5, 0.5, 0.9)
    from bidgate.pdfdoc import PdfInputError

    with pytest.raises(PdfInputError):
        render_page_crop_png(doc.path, 99, candidate.bbox)
    with pytest.raises(PdfInputError):
        render_page_crop_png(doc.path, 3, {"x0": -0.1, "y0": 0.0,
                                           "x1": 0.5, "y1": 0.5})
    with pytest.raises(PdfInputError):
        render_page_crop_png(doc.path, 3, candidate.bbox, scale=99.0)


def test_live_adapter_sends_scan_image_and_returns_candidates(tmp_path, monkeypatch):
    requests = []

    class FakeResponse:
        def read(self):
            return json.dumps({"choices": [{"message": {"content": json.dumps({
                "rules": [], "facts": [],
                "image_candidates": [raw_candidate()],
            })}}]}).encode()

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    def fake_urlopen(req, timeout=None):
        requests.append(req)
        return FakeResponse()

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
    adapter = create_adapter({
        "BIDGATE_MODEL_MODE": "live", "BIDGATE_MODEL_NAME": "stub-model",
        "BIDGATE_MODEL_API_KEY": "test-key",
    })
    raw = adapter.extract_document(scan_doc())
    assert set(raw) >= {"rules", "facts", "image_candidates"}
    assert raw["image_candidates"][0]["id"] == "auth_img_1"
    payload = json.loads(requests[0].data.decode("utf-8"))
    content = payload["messages"][1]["content"]
    assert any(part.get("type") == "image_url" for part in content)


def test_fake_adapter_existing_fixtures_keep_legacy_shape():
    fixtures = pathlib.Path(__file__).parent / "fixtures"
    clean = json.loads(
        (fixtures / "fake_responses" / "clean.json").read_text(encoding="utf-8"))
    adapter = FakeFileAdapter(data=clean)
    doc = load_pdf(fixtures / "bid_clean.pdf", "bid", "bid")
    raw = adapter.extract_document(doc)
    assert raw["image_candidates"] == []
    assert len(raw["rules"]) == 0 and len(raw["facts"]) == 3
    with pytest.raises(ModelError):
        FakeFileAdapter(data={"bid": {"image_candidates": "nope"}}) \
            .extract_document(doc)


def test_fake_adapter_candidate_passthrough_then_risks_parse():
    doc = scan_doc()
    adapter = FakeFileAdapter(data={"bid": {
        "rules": [], "facts": [], "image_candidates": [raw_candidate()]}})
    raw = adapter.extract_document(doc)
    candidates, diagnostics = parse_image_candidates(
        raw["image_candidates"], doc)
    assert diagnostics == ()
    assert candidates[0].material_key == "authorization_letter"


# ---------------------------------------------------------------------------
# Semantic split trap + silent-omission canary + report crop helper
# ---------------------------------------------------------------------------


def test_semantic_split_ignores_evidence_and_description_keeps_all_quotes():
    fixtures = pathlib.Path(__file__).parent / "fixtures"
    rfp = load_pdf(fixtures / "rfp.pdf", "rfp", "rfp")
    other = load_pdf(fixtures / "bid_clean.pdf", "rfp", "addendum1")
    from decimal import Decimal

    rule_a = Rule(id="price_limit", kind="price_limit", mandatory=True,
                  description="first wording", amount=Decimal("10"),
                  unit="万元/年", currency="CNY",
                  evidence=(EvidenceRef("rfp", 2, "最高限价：10万元/年"),))
    rule_b = Rule(id="price_limit", kind="price_limit", mandatory=True,
                  description="second wording", amount=Decimal("10.0"),
                  unit="万元/年", currency="CNY",
                  evidence=(EvidenceRef("rfp", 2, "投标总价：95000元/年"),))
    unique, conflicts = semantic_split_conflicts([(rule_a, rfp), (rule_b, other)])
    assert conflicts == frozenset()
    assert [r.id for r in unique] == ["price_limit"]
    rejected: list[dict] = []
    grounded = ground_all([(rule_a, rfp), (rule_b, other)], rejected, "rule")
    assert rejected == []
    assert {e["source_label"] for e in grounded["price_limit"]} == {
        "rfp", "addendum1"}


def test_semantic_split_contradictory_price_conflicts_and_keeps_evidence():
    from decimal import Decimal

    fixtures = pathlib.Path(__file__).parent / "fixtures"
    rfp = load_pdf(fixtures / "rfp.pdf", "rfp", "rfp")
    other = load_pdf(fixtures / "bid_clean.pdf", "rfp", "addendum1")
    rule_a = Rule(id="price_limit", kind="price_limit", mandatory=True,
                  amount=Decimal("10"), unit="万元/年", currency="CNY",
                  evidence=(EvidenceRef("rfp", 2, "最高限价：10万元/年"),))
    rule_b = Rule(id="price_limit", kind="price_limit", mandatory=True,
                  amount=Decimal("9.5"), unit="万元/年", currency="CNY",
                  evidence=(EvidenceRef("rfp", 2, "投标总价：95000元/年"),))
    unique, conflicts = semantic_split_conflicts([(rule_a, rfp), (rule_b, other)])
    assert conflicts == {"price_limit"}
    rejected: list[dict] = []
    grounded = ground_all([(rule_a, rfp), (rule_b, other)], rejected, "rule")
    assert {e["source_label"] for e in grounded["price_limit"]} == {
        "rfp", "addendum1"}


def test_silent_omission_canary_backstop_still_catches_authorization():
    # Offline eval canary for the staged harness adapter: a transport
    # that silently omits the authorization rule (no error) must still
    # be caught by the unconditional deterministic backstop merge.
    doc = load("rfp_high_risk.pdf", "rfp", "rfp")
    adapter = FakeFileAdapter(data={"rfp": {"rules": [], "facts": []}})
    raw = adapter.extract_document(doc)
    assert raw["rules"] == []  # silent omission, no failure signal
    merge = incorporate_backstop([], [doc])
    bid = load("bid_high_risk_missing.pdf", "bid", "bid")
    findings, _rej = evaluate_with(
        merge.instances, [bid_missing_auth_fact(bid)],
        merge.conflict_rule_ids)
    auth = finding(findings, "authorization_required")
    assert auth.status == "fail"
    assert auth.reasons == ["missing_required_material"]


def test_report_crop_helper_recovers_verified_crop_and_refuses_stale_hash(tmp_path):
    doc = scan_doc()
    candidate = parsed_candidate(doc)
    assessment = assess_image_candidate(candidate, doc, as_of=date(2026, 1, 1))
    report = {"image_candidates": [assessment.to_dict()]}
    result = crop_candidate_from_report(report, "auth_img_1", {"bid": doc})
    assert result.png_bytes.startswith(b"\x89PNG")
    out = tmp_path / "crop.png"
    written = write_candidate_crop_from_report(
        report, "auth_img_1", {"bid": doc}, out)
    assert out.read_bytes() == result.png_bytes
    assert written["crop_png_sha256"] == result.png_sha256
    with pytest.raises(FileExistsError):
        write_candidate_crop_from_report(report, "auth_img_1", {"bid": doc}, out)
    stale = copy.deepcopy(report)
    stale["image_candidates"][0]["source"]["sha256"] = "0" * 64
    stale_out = tmp_path / "stale.png"
    with pytest.raises(ValueError):
        write_candidate_crop_from_report(
            stale, "auth_img_1", {"bid": doc}, stale_out)
    assert not stale_out.exists()
    with pytest.raises(ValueError):
        crop_candidate_from_report(report, "missing_id", {"bid": doc})


# ---------------------------------------------------------------------------
# Per-chunk telemetry: both adapters, transport-independent key
# "chunk_records" (coordinate with the harness owner via contract note)
# ---------------------------------------------------------------------------


def _stub_response(payload_dict):
    class FakeResponse:
        def read(self):
            return json.dumps({"choices": [{"message": {"content":
                json.dumps(payload_dict)}}]}).encode()

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    return FakeResponse()


def _live_adapter(monkeypatch, handler, pages_per_request=2):
    seen = []

    def fake_urlopen(req, timeout=None):
        payload = json.loads(req.data.decode("utf-8"))
        seen.append(payload)
        first_text = payload["messages"][1]["content"][0]["text"]
        match = __import__("re").search(r"physical pages (\d+)-(\d+)", first_text)
        first, last = int(match.group(1)), int(match.group(2))
        return handler(first, last, payload)

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
    adapter = create_adapter({
        "BIDGATE_MODEL_MODE": "live", "BIDGATE_MODEL_NAME": "stub-model",
        "BIDGATE_MODEL_API_KEY": "SECRETKEY", "BIDGATE_PAGES_PER_REQUEST": str(pages_per_request),
    })
    return adapter, seen


def _rfp_fixture_doc():
    fixtures = pathlib.Path(__file__).parent / "fixtures"
    return load_pdf(fixtures / "rfp.pdf", "rfp", "rfp")


def test_live_adapter_uneven_chunks_records_success_ranges(monkeypatch):
    def handler(first, last, payload):
        return _stub_response({
            "rules": [{"id": f"r{first}", "evidence": [
                {"role": "rfp", "page": first, "snippet": "x"}]}],
            "facts": [], "image_candidates": []})

    adapter, _seen = _live_adapter(monkeypatch, handler, pages_per_request=2)
    raw = adapter.extract_document(_rfp_fixture_doc())
    assert [r["evidence"][0]["page"] for r in raw["rules"]] == [1, 3, 5]
    records = raw["chunk_records"]
    assert [(r["page_start"], r["page_end"], r["status"]) for r in records] == [
        (1, 2, "success"), (3, 4, "success"), (5, 5, "success")]
    assert [r["rules_count"] for r in records] == [1, 1, 1]
    assert all(r["label"] == "rfp" and r["reason"] is None for r in records)


def test_live_adapter_chunk_failure_preserves_partial_and_bounds_reason(monkeypatch):
    def handler(first, last, payload):
        if (first, last) == (3, 4):
            raise RuntimeError("Bearer SECRETKEY " + "x" * 400)
        return _stub_response({
            "rules": [{"id": f"r{first}", "evidence": [
                {"role": "rfp", "page": first, "snippet": "x"}]}],
            "facts": [], "image_candidates": []})

    adapter, _seen = _live_adapter(monkeypatch, handler, pages_per_request=2)
    with pytest.raises(ModelError) as caught:
        adapter.extract_document(_rfp_fixture_doc())
    exc = caught.value
    assert [r.status for r in exc.chunk_records] == [
        "success", "failed", "success"]
    assert [r["evidence"][0]["page"] for r in exc.partial["rules"]] == [1, 5]
    failed = exc.chunk_records[1].to_dict()
    assert failed["reason_code"] == "chunk_failed"
    assert len(failed["reason"]) <= 240
    assert "SECRETKEY" not in json.dumps(failed)
    assert adapter.chunk_records == exc.chunk_records


@pytest.mark.parametrize("kind", ["evidence", "candidate"])
def test_live_adapter_refuses_pages_outside_request_range(monkeypatch, kind):
    def handler(first, last, payload):
        if (first, last) == (1, 2):
            if kind == "evidence":
                return _stub_response({
                    "rules": [{"id": "bad", "evidence": [
                        {"role": "rfp", "page": 5, "snippet": "x"}]}],
                    "facts": [], "image_candidates": []})
            return _stub_response({
                "rules": [], "facts": [],
                "image_candidates": [{"id": "c1", "page": 99}]})
        return _stub_response({
            "rules": [{"id": f"r{first}", "evidence": [
                {"role": "rfp", "page": first, "snippet": "x"}]}],
            "facts": [], "image_candidates": []})

    adapter, _seen = _live_adapter(monkeypatch, handler, pages_per_request=2)
    with pytest.raises(ModelError) as caught:
        adapter.extract_document(_rfp_fixture_doc())
    exc = caught.value
    assert exc.chunk_records[0].status == "failed"
    assert exc.chunk_records[0].reason_code == "page_outside_request_range"
    assert [r["evidence"][0]["page"] for r in exc.partial["rules"]] == [3, 5]


def test_live_adapter_scan_render_failure_is_explicit_in_record(monkeypatch):
    def failing_render(path, page):
        raise RuntimeError("render boom SECRETKEY")

    monkeypatch.setattr("bidgate.model.render_page_png", failing_render)

    def handler(first, last, payload):
        return _stub_response({"rules": [], "facts": [], "image_candidates": []})

    adapter, seen = _live_adapter(monkeypatch, handler, pages_per_request=20)
    raw = adapter.extract_document(scan_doc())
    record = raw["chunk_records"][0]
    assert record["status"] == "success"
    assert record["scan_pages"] == [3]
    assert record["scan_render_failures"][0]["page"] == 3
    assert "SECRETKEY" not in record["scan_render_failures"][0]["reason"]
    content = seen[0]["messages"][1]["content"]
    assert not any(part.get("type") == "image_url" for part in content)


def test_fake_adapter_uneven_chunk_records_and_single_aggregation():
    doc = _rfp_fixture_doc()
    rules = [{"id": f"r{p}", "evidence": [
        {"role": "rfp", "page": p, "snippet": "x"}]} for p in (1, 3, 5)]
    adapter = FakeFileAdapter(
        data={"rfp": {"rules": rules, "facts": []}}, pages_per_request=2)
    raw = adapter.extract_document(doc)
    assert len(raw["rules"]) == 3
    assert [(r["page_start"], r["page_end"]) for r in raw["chunk_records"]] == [
        (1, 2), (3, 4), (5, 5)]
    assert [r["rules_count"] for r in raw["chunk_records"]] == [1, 1, 1]
    scan = FakeFileAdapter(data={"bid": {"rules": [], "facts": []}},
                           pages_per_request=2)
    scan_raw = scan.extract_document(scan_doc())
    assert scan_raw["chunk_records"][1]["scan_pages"] == [3]


def test_fake_adapter_error_and_out_of_range_records_are_bounded():
    doc = scan_doc()
    adapter = FakeFileAdapter(data={"bid": {"error": "boom " + "y" * 400}})
    with pytest.raises(ModelError) as caught:
        adapter.extract_document(doc)
    record = caught.value.chunk_records[0].to_dict()
    assert record["status"] == "failed"
    assert record["reason_code"] == "fake_error"
    assert len(record["reason"]) <= 240
    assert caught.value.partial == {
        "rules": [], "facts": [], "image_candidates": []}
    bad = FakeFileAdapter(data={"bid": {"rules": [], "facts": [{
        "id": "f", "kind": "bid_price",
        "evidence": [{"role": "bid", "page": 99, "snippet": "x"}]}]}})
    with pytest.raises(ModelError) as caught2:
        bad.extract_document(doc)
    assert caught2.value.chunk_records[0].reason_code == \
        "page_outside_request_range"
