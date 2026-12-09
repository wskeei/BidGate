"""Run orchestration: load PDFs, classify input scope locally, extract
once per document with the single configured model, ground evidence
locally, evaluate deterministic checks, roll up a report that can only
be green when scope and processing coverage are both complete.

Scope is enforced at this boundary: an RFP-side response may only add
rules, a BID-side response may only add facts. Cross-role output is
ignored and recorded as a model failure (fail closed). Same-id rules
from different documents (e.g. main vs addendum) that conflict are
never silently last-wins; the finding stays unknown with both citations.

The report carries three separate coverage axes: ``scope`` (what was
supplied, decided from local document text only), ``processing`` (what
was extracted/grounded, per document and page), and ``findings`` (the
per-rule conclusions). A known mandatory fail stays ``fail`` even when
scope is incomplete; everything else unfinished is ``incomplete``.
"""
from __future__ import annotations

import os
import pathlib
import re

from . import checks
from .grounding import ground_all
from .model import ModelError, adapter_info, create_adapter
from .models import parse_extraction
from .pdfdoc import PdfInputError, load_pdf
from .reports import (compute_fingerprint, created_at_utc, file_sha256, make_run_id,
                      persist_report, sanitize_model_config)
from .scope import classify_scope, unknown_scope

DISCLAIMER = (
    "MVP report over detected facts only. It is not a legal-validity "
    "opinion and does not claim all tender rules are covered."
)

EXIT_CODES = {"pass": 0, "fail": 1, "incomplete": 2, "error": 2}

NEXT_ACTIONS_BY_REASON = {
    "price_exceeds_limit": "Lower the bid price to at or below the cited limit, "
                           "re-export the final bid PDF, and rerun the full check.",
    "missing_required_material": "Add the required material named by the cited rule "
                                 "to the bid, re-export the final bid PDF, and rerun "
                                 "the full check.",
    "missing_conditional_material": "Provide the conditional material or document "
                                    "that its condition is not met, then rerun the "
                                    "full check.",
    "missing_bid_price_fact": "The bid price was not established from the bid. Verify "
                              "the cited bid pages manually and rerun with a readable "
                              "final bid PDF.",
    "missing_material_fact": "The required material fact was not established from "
                             "the bid. Verify the cited bid pages manually and rerun.",
    "fact_evidence_not_grounded": "Open the cited bid page: the extracted fact's "
                                  "evidence text is not on that page. Do not rely on "
                                  "this finding; fix the bid PDF and rerun.",
    "rule_evidence_not_grounded": "Open the cited tender page: the extracted rule's "
                                  "evidence text is not on that page. Do not rely on "
                                  "this finding; rerun the full check.",
    "conflicting_rule_definition": "Resolve the conflicting tender definitions cited "
                                   "for this rule (supply the applicable version set) "
                                   "and rerun; neither definition was preferred.",
    "conflicting_fact_definition": "Resolve the conflicting bid definitions cited "
                                   "for this rule and rerun.",
    "unsupported_check_in_mvp": "Verify this item through the required external or "
                                "manual channel; this tool does not check it.",
    "ambiguous_material_presence": "Manually verify whether the cited material is "
                                   "present on the cited bid pages, then rerun.",
    "amount_mismatch_with_evidence": "The claimed amount disagrees with the cited "
                                     "evidence amount. Correct the bid PDF and rerun.",
    "amount_not_established_from_evidence": "No supported amount+unit with the "
                                            "expected label was found in the cited "
                                            "evidence. Correct the bid PDF and rerun.",
}

_NEXT_ACTION_BY_STATUS = {
    "pass": "No action required for this rule. Keep the cited evidence with the "
            "submission record.",
    "fail": "Fix the bid documents cited for this rule and rerun the full check.",
    "unknown": "Manually verify the cited pages for this rule; rerun only after the "
               "underlying document or evidence issue is fixed.",
    "out_of_scope": "Check this item through the required external or manual "
                    "channel; this tool does not verify it.",
    "not_applicable": "No action required while the cited condition remains not met.",
}


def _next_action(finding: dict) -> str:
    for reason in finding.get("reasons") or []:
        if reason in NEXT_ACTIONS_BY_REASON:
            return NEXT_ACTIONS_BY_REASON[reason]
    return _NEXT_ACTION_BY_STATUS.get(finding.get("status", ""), "")


def _as_path_list(value) -> list[pathlib.Path]:
    if value is None:
        return []
    if isinstance(value, (str, pathlib.Path)):
        return [pathlib.Path(value)]
    return [pathlib.Path(item) for item in value]


def _source_kind(label: str) -> str:
    if label == "rfp":
        return "tender"
    if label.startswith("addendum"):
        return "addendum"
    if label.startswith("attachment"):
        return "attachment"
    return "bid"


def _build_sources(specs) -> list[dict]:
    sources = []
    for path, role, label in specs:
        try:
            absolute = str(pathlib.Path(path).resolve())
        except Exception:
            absolute = str(pathlib.Path(path).absolute())
        size = None
        sha256 = None
        try:
            candidate = pathlib.Path(absolute)
            if candidate.is_file():
                size = candidate.stat().st_size
                sha256 = file_sha256(candidate)
        except Exception:
            size = None
            sha256 = None
        sources.append({
            "id": label,
            "label": label,
            "role": role,
            "kind": _source_kind(label),
            "path": absolute,
            "file": pathlib.Path(path).name,
            "sha256": sha256,
            "size": size,
            "pages": 0,
        })
    return sources


def _load_docs(specs):
    docs = []
    errors = []
    for path, role, label in specs:
        try:
            docs.append(load_pdf(path, role, label))
        except PdfInputError as exc:
            errors.append({"path": str(path), "reason": str(exc)})
    return docs, errors


def _documents_summary(docs) -> list[dict]:
    return [
        {"label": d.label, "role": d.role, "file": d.file_name,
         "pages": len(d.pages),
         "scan_like_pages": [p.page for p in d.pages if p.scan_like],
         "low_text_pages": [p.page for p in d.pages if p.low_text]}
        for d in docs
    ]


def _pages_summary(docs) -> list[dict]:
    return [
        {"label": d.label, "role": d.role, "file": d.file_name,
         "page": p.page, "scan_like": p.scan_like, "low_text": p.low_text,
         "text_chars": len(p.normalized)}
        for d in docs for p in d.pages
    ]


def _make_coverage(docs, scope, *, rules_extracted=0, facts_extracted=0,
                   findings_counts=None, evidence_rejected=0, failures=None,
                   reasons=None, extraction=None, complete=False):
    reasons = reasons if reasons is not None else []
    failures = failures if failures is not None else []
    extraction = extraction if extraction is not None else []
    processing = {
        "documents": _documents_summary(docs),
        "pages": _pages_summary(docs),
        "extraction": extraction,
        "rules_extracted": rules_extracted,
        "facts_extracted": facts_extracted,
        "evidence_rejected": evidence_rejected,
        "model_failures": failures,
        "reasons": reasons,
    }
    coverage = {
        "documents": processing["documents"],
        "rules_extracted": rules_extracted,
        "facts_extracted": facts_extracted,
        "findings": findings_counts if findings_counts is not None else
            {"pass": 0, "fail": 0, "unknown": 0, "out_of_scope": 0, "not_applicable": 0},
        "evidence_rejected": evidence_rejected,
        "model_failures": failures,
        "reasons": reasons,
        "complete": complete,
        "scope": scope,
        "processing": processing,
    }
    return coverage, processing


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


def _env_map(env) -> dict:
    return os.environ if env is None else env


_AUTH_SESSION_KEY_RE = re.compile(
    r"(auth|session|cookie|header|credential|secret|password|token|api[_-]?key)",
    re.IGNORECASE)


def _unconfigured_model_info(env) -> dict:
    envmap = _env_map(env)
    model_name = (envmap.get("BIDGATE_MODEL_NAME") or "").strip() or None
    base_url = (envmap.get("BIDGATE_MODEL_BASE_URL") or "").strip() or None
    return sanitize_model_config(
        {"mode": "unconfigured", "model": model_name, "base_url": base_url})


def _model_config_for_report(adapter, env) -> dict:
    info = sanitize_model_config(adapter_info(adapter))
    if info.get("mode") == "fake-file":
        fake_path = (_env_map(env).get("BIDGATE_FAKE_MODEL_FILE") or "").strip()
        info["fake_file_sha256"] = file_sha256(fake_path) if fake_path else None
    return info


def _adapter_report_config(adapter) -> dict:
    """Identity-only report config for a caller-supplied adapter.

    The adapter's ``report_config()`` is trusted only as an identifier:
    secret/session/auth shaped keys (at any depth, via
    ``sanitize_model_config`` plus this filter) never enter the report
    or the fingerprint, and the mode is always reported as harness.
    """
    raw = adapter.report_config()
    if not isinstance(raw, dict):
        raise ModelError("extraction_adapter report_config() must return a dict")
    clean = {
        key: value
        for key, value in sanitize_model_config(raw).items()
        if not _AUTH_SESSION_KEY_RE.search(str(key))
    }
    clean["mode"] = "harness"
    return clean


def run_check(rfp, bid, addenda=None, env=None, attachments=None,
              confirmations=None, report_dir=None, *,
              extraction_adapter=None) -> tuple[dict, int]:
    """Run one check.

    ``addenda``/``attachments`` are rfp-side PDFs in supplied order;
    ``env`` stays the fourth positional argument for legacy callers.
    ``confirmations`` (optional) may resolve a genuine lot/version
    ambiguity only; it never marks a missing file as supplied and never
    upgrades a notice/draft/unknown scope. When ``report_dir`` is given
    the finished report is persisted there (fail closed if it cannot
    be); the CLI always passes its report directory, MCP may pass one
    or call ``bidgate.reports.persist_report`` itself.

    ``extraction_adapter`` (keyword-only, optional) is a caller-owned
    extraction adapter for harness use without an API key: it must
    implement ``extract_document(doc) -> dict`` and
    ``report_config() -> dict``. When present it is called normally
    instead of the env-configured adapter, the report model mode is
    ``harness``, and the fingerprint uses only its identity config
    (no auth/session payload). This module implements no harness
    protocol; that seam belongs to the adapter owner. The CLI does
    not pass an adapter and keeps its fake/live env behavior.
    """
    rfp_path = pathlib.Path(rfp)
    bid_path = pathlib.Path(bid)
    addendum_paths = _as_path_list(addenda)
    attachment_paths = _as_path_list(attachments)

    specs = [(rfp_path, "rfp", "rfp")]
    specs += [(p, "rfp", f"addendum{i}") for i, p in enumerate(addendum_paths, 1)]
    specs += [(p, "rfp", f"attachment{i}") for i, p in enumerate(attachment_paths, 1)]
    specs.append((bid_path, "bid", "bid"))

    sources = _build_sources(specs)
    docs, errors = _load_docs(specs)
    docs_by_label = {d.label: d for d in docs}
    for source in sources:
        doc = docs_by_label.get(source["label"])
        if doc is not None:
            source["pages"] = len(doc.pages)

    run_id = make_run_id()
    scope = unknown_scope("input_validation_failed") if errors else classify_scope(
        docs, confirmations=confirmations)
    coverage, processing = _make_coverage(docs, scope)
    stored_confirmations = confirmations
    if isinstance(confirmations, (dict, list)):
        import json as _json
        stored_confirmations = _json.loads(_json.dumps(confirmations, default=str))

    report = {
        "schema_version": 1,
        "run_id": run_id,
        "created_at": created_at_utc(),
        "fingerprint": None,
        "status": "error",
        "disclaimer": DISCLAIMER,
        "inputs": {
            "rfp": next((s["path"] for s in sources if s["id"] == "rfp"), str(rfp_path)),
            "bid": next((s["path"] for s in sources if s["id"] == "bid"), str(bid_path)),
            "addenda": [s["path"] for s in sources if s["kind"] == "addendum"],
            "attachments": [s["path"] for s in sources if s["kind"] == "attachment"],
            "sources": sources,
        },
        "model": {"mode": "none", "model": None, "base_url": None},
        "confirmations": stored_confirmations,
        "findings": [],
        "rejected_evidence": [],
        "errors": errors,
        "coverage": coverage,
        "processing": processing,
        "scope": scope,
    }

    def _fingerprint(model_config) -> str:
        canonical = [{"id": s["id"], "role": s["role"], "sha256": s["sha256"],
                      "pages": s["pages"]} for s in sources]
        return compute_fingerprint(canonical, model_config, stored_confirmations)

    def _finish(status: str) -> tuple[dict, int]:
        report["status"] = status
        exit_code = EXIT_CODES[status]
        if report_dir is not None:
            directory = pathlib.Path(report_dir)
            report["report_path"] = str(directory / f"{run_id}.json")
            try:
                persist_report(report, directory)
            except Exception as exc:
                report["errors"] = list(report.get("errors") or []) + [
                    {"path": str(directory),
                     "reason": f"report_persistence_failed: {exc}"}]
                for reasons_list in (report["coverage"]["reasons"],
                                     report["processing"]["reasons"]):
                    if "report_persistence_failed" not in reasons_list:
                        reasons_list.append("report_persistence_failed")
                if status == "pass":
                    status = "incomplete"
                    report["status"] = status
                    report["coverage"]["complete"] = False
                    exit_code = EXIT_CODES[status]
        return report, exit_code

    if errors:
        report["fingerprint"] = _fingerprint(report["model"])
        report["coverage"]["reasons"] = ["input_validation_failed"]
        report["processing"]["reasons"] = report["coverage"]["reasons"]
        report["processing"]["extraction"] = [
            {"label": d.label, "role": d.role, "file": d.file_name,
             "status": "not_extracted", "reason": "input_validation_failed"}
            for d in docs
        ]
        return _finish("error")

    failures: list[dict] = []
    extraction_results: list[dict] = []
    adapter = None
    if extraction_adapter is not None:
        try:
            report["model"] = _adapter_report_config(extraction_adapter)
            adapter = extraction_adapter
        except Exception as exc:
            adapter = None
            reason = f"model_not_configured: {exc}"
            failures = [{"label": d.label, "reason": reason} for d in docs]
            extraction_results = [
                {"label": d.label, "role": d.role, "file": d.file_name,
                 "status": "failed", "reason": reason}
                for d in docs
            ]
            report["model"] = {"mode": "harness", "model": None, "base_url": None}
    else:
        try:
            adapter = create_adapter(env)
            report["model"] = _model_config_for_report(adapter, env)
        except ModelError as exc:
            adapter = None
            reason = f"model_not_configured: {exc}"
            failures = [{"label": d.label, "reason": reason} for d in docs]
            extraction_results = [
                {"label": d.label, "role": d.role, "file": d.file_name,
                 "status": "failed", "reason": reason}
                for d in docs
            ]
            report["model"] = _unconfigured_model_info(env)
    report["fingerprint"] = _fingerprint(report["model"])

    rule_instances: list[tuple] = []  # (Rule, source PdfDoc)
    fact_instances: list[tuple] = []  # (Fact, source PdfDoc)
    if adapter is not None:
        for doc in docs:  # main RFP first, then addenda/attachments, then bid
            try:
                raw = adapter.extract_document(doc)
                doc_rules, doc_facts = parse_extraction(raw)
            except ModelError as exc:
                reason = f"model_extraction_failed: {exc}"
                failures.append({"label": doc.label, "reason": reason})
                extraction_results.append(
                    {"label": doc.label, "role": doc.role, "file": doc.file_name,
                     "status": "failed", "reason": reason})
                continue
            except ValueError as exc:
                reason = f"model_output_invalid: {exc}"
                failures.append({"label": doc.label, "reason": reason})
                extraction_results.append(
                    {"label": doc.label, "role": doc.role, "file": doc.file_name,
                     "status": "failed", "reason": reason})
                continue
            except Exception as exc:
                # A caller-supplied harness adapter may raise its own
                # exception types; any extraction failure fails closed
                # rather than propagating as a verdict. Built-in
                # adapters keep their existing error surface.
                if extraction_adapter is None:
                    raise
                reason = f"model_extraction_failed: {exc}"
                failures.append({"label": doc.label, "reason": reason})
                extraction_results.append(
                    {"label": doc.label, "role": doc.role, "file": doc.file_name,
                     "status": "failed", "reason": reason})
                continue
            extraction_results.append(
                {"label": doc.label, "role": doc.role, "file": doc.file_name,
                 "status": "extracted", "reason": None})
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
    finding_dicts = []
    for finding in findings:
        data = finding.to_dict()
        data["next_action"] = _next_action(data)
        finding_dicts.append(data)

    findings_counts = {"pass": 0, "fail": 0, "unknown": 0,
                       "out_of_scope": 0, "not_applicable": 0}
    for finding in findings:
        findings_counts[finding.status] = findings_counts.get(finding.status, 0) + 1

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
    scope_incomplete = not scope.get("complete")
    if scope_incomplete:
        reasons.append("input_scope_incomplete")

    # Rehash every supplied path before the verdict is fixed: if a file
    # was replaced/deleted while the model ran, the findings no longer
    # describe the bytes now at those paths, so the run cannot stand
    # as pass (or fail) -- it is incomplete and the saved report will
    # verify as stale against the current files.
    changed_sources = []
    for source in sources:
        current_path = pathlib.Path(source["path"])
        current_sha = file_sha256(current_path) if current_path.is_file() else None
        if current_sha != source["sha256"]:
            changed_sources.append(source)
    if changed_sources:
        reasons.append("source_changed_during_run")

    if changed_sources:
        status = "incomplete"
    elif any(f.status == "fail" and f.mandatory for f in findings):
        status = "fail"
    elif (scope_incomplete
          or any(f.status in ("unknown", "out_of_scope") for f in findings)
          or any(f.status == "fail" for f in findings)
          or failures or rejected or not rules
          or conflict_rule_ids or conflict_fact_ids
          or "scan_pages_present" in reasons):
        status = "incomplete"
    else:
        status = "pass"

    final_reasons = reasons if status != "pass" else []
    coverage, processing = _make_coverage(
        docs, scope,
        rules_extracted=len(rules),
        facts_extracted=len(facts),
        findings_counts=findings_counts,
        evidence_rejected=len(rejected),
        failures=failures,
        reasons=final_reasons,
        extraction=extraction_results,
        complete=status == "pass",
    )

    report.update({
        "findings": finding_dicts,
        "rejected_evidence": rejected,
        "errors": [{"path": s["path"], "reason": "source_changed_during_run"}
                   for s in changed_sources],
        "coverage": coverage,
        "processing": processing,
        "scope": scope,
    })
    return _finish(status)
