"""Run orchestration: load PDFs, extract once per document with the single
configured model, ground evidence locally, evaluate deterministic checks,
roll up a report that can only be green when coverage is complete.

Scope is enforced at this boundary: an RFP-side response may only add
rules, a BID-side response may only add facts. Cross-role output is
ignored and recorded as a model failure (fail closed). Same-id rules
from different documents (e.g. main vs addendum) that conflict are
never silently last-wins; the finding stays unknown with both citations.
"""
from __future__ import annotations

import pathlib

from . import checks
from .grounding import ground_all
from .model import ModelError, adapter_info, create_adapter
from .models import parse_extraction
from .pdfdoc import PdfInputError, load_pdf

DISCLAIMER = (
    "MVP report over detected facts only. It is not a legal-validity "
    "opinion and does not claim all tender rules are covered."
)

EXIT_CODES = {"pass": 0, "fail": 1, "incomplete": 2, "error": 2}


def _load_docs(rfp: pathlib.Path, bid: pathlib.Path,
               addenda: list[pathlib.Path]):
    docs = []
    errors = []
    specs = [(rfp, "rfp", "rfp")]
    specs += [(p, "rfp", f"addendum{i}") for i, p in enumerate(addenda, 1)]
    specs.append((bid, "bid", "bid"))
    for path, role, label in specs:
        try:
            docs.append(load_pdf(path, role, label))
        except PdfInputError as exc:
            errors.append({"path": str(path), "reason": str(exc)})
    return docs, errors


def _empty_coverage(docs) -> dict:
    return {
        "documents": [
            {"label": d.label, "role": d.role, "file": d.file_name,
             "pages": len(d.pages),
             "scan_like_pages": [p.page for p in d.pages if p.scan_like],
             "low_text_pages": [p.page for p in d.pages if p.low_text]}
            for d in docs
        ],
        "rules_extracted": 0,
        "facts_extracted": 0,
        "findings": {"pass": 0, "fail": 0, "unknown": 0,
                     "out_of_scope": 0, "not_applicable": 0},
        "evidence_rejected": 0,
        "model_failures": [],
        "reasons": [],
        "complete": False,
    }


def _split_conflicts(instances):
    """Group instances by id; ids with differing definitions conflict."""
    by_id: dict[str, list] = {}
    for item, doc in instances:
        by_id.setdefault(item.id, []).append((item, doc))
    unique = []
    conflicts = set()
    for item_id, group in by_id.items():
        distinct = {item for item, _doc in group}
        if len(distinct) > 1:
            conflicts.add(item_id)
        unique.append(group[0][0])
    return unique, frozenset(conflicts)


def run_check(rfp: pathlib.Path, bid: pathlib.Path,
              addenda: list[pathlib.Path] | None = None,
              env: dict | None = None) -> tuple[dict, int]:
    addenda = addenda or []
    docs, errors = _load_docs(rfp, bid, addenda)
    report = {
        "status": "error",
        "disclaimer": DISCLAIMER,
        "inputs": {
            "rfp": str(rfp), "bid": str(bid),
            "addenda": [str(p) for p in addenda],
        },
        "model": {"mode": "none", "model": None, "base_url": None},
        "findings": [],
        "rejected_evidence": [],
        "errors": errors,
        "coverage": _empty_coverage(docs),
    }
    if errors:
        report["coverage"]["reasons"] = ["input_validation_failed"]
        return report, EXIT_CODES["error"]

    failures: list[dict] = []
    try:
        adapter = create_adapter(env)
        report["model"] = adapter_info(adapter)
    except ModelError as exc:
        adapter = None
        failures = [{"label": d.label, "reason": f"model_not_configured: {exc}"}
                    for d in docs]
        report["model"] = {"mode": "unconfigured", "model": None, "base_url": None}

    rule_instances: list[tuple] = []  # (Rule, source PdfDoc)
    fact_instances: list[tuple] = []  # (Fact, source PdfDoc)
    if adapter is not None:
        for doc in docs:  # main RFP first, then addenda, then bid
            try:
                raw = adapter.extract_document(doc)
                doc_rules, doc_facts = parse_extraction(raw)
            except ModelError as exc:
                failures.append({"label": doc.label,
                                 "reason": f"model_extraction_failed: {exc}"})
                continue
            except ValueError as exc:
                failures.append({"label": doc.label,
                                 "reason": f"model_output_invalid: {exc}"})
                continue
            if doc.role == "rfp":
                if doc_facts:
                    failures.append({
                        "label": doc.label,
                        "reason": "role_scope_violation: rfp document "
                                  "returned facts (ignored)",
                    })
                rule_instances.extend((rule, doc) for rule in doc_rules)
            else:
                if doc_rules:
                    failures.append({
                        "label": doc.label,
                        "reason": "role_scope_violation: bid document "
                                  "returned rules (ignored)",
                    })
                fact_instances.extend((fact, doc) for fact in doc_facts)

    rules, conflict_rule_ids = _split_conflicts(rule_instances)
    facts, conflict_fact_ids = _split_conflicts(fact_instances)
    rejected: list[dict] = []
    grounded_rules = ground_all(rule_instances, rejected, "rule") \
        if rule_instances else {}
    grounded_facts = ground_all(fact_instances, rejected, "fact") \
        if fact_instances else {}
    findings = checks.evaluate(rules, facts, grounded_rules, grounded_facts,
                               conflict_rule_ids, conflict_fact_ids)

    coverage = _empty_coverage(docs)
    coverage["rules_extracted"] = len(rules)
    coverage["facts_extracted"] = len(facts)
    coverage["evidence_rejected"] = len(rejected)
    coverage["model_failures"] = failures
    for finding in findings:
        coverage["findings"][finding.status] = \
            coverage["findings"].get(finding.status, 0) + 1

    reasons: list[str] = []
    if failures:
        reasons.append("model_failure")
    if not rules:
        reasons.append("insufficient_coverage_no_rules")
    if rejected:
        reasons.append("evidence_rejected")
    if conflict_rule_ids:
        reasons.append("conflicting_rule_definition")
    if conflict_fact_ids:
        reasons.append("conflicting_fact_definition")
    if any(d.pages and any(p.scan_like for p in d.pages) for d in docs):
        reasons.append("scan_pages_present")

    if any(f.status == "fail" and f.mandatory for f in findings):
        status = "fail"
    elif (any(f.status in ("unknown", "out_of_scope") for f in findings)
          or any(f.status == "fail" for f in findings)
          or failures or rejected or not rules
          or conflict_rule_ids or conflict_fact_ids
          or "scan_pages_present" in reasons):
        status = "incomplete"
    else:
        status = "pass"
    if status != "pass":
        for reason in reasons:
            if reason not in coverage["reasons"]:
                coverage["reasons"].append(reason)
    coverage["complete"] = status == "pass"

    report.update({
        "status": status,
        "findings": [f.to_dict() for f in findings],
        "rejected_evidence": rejected,
        "errors": [],
        "coverage": coverage,
    })
    return report, EXIT_CODES[status]
