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

import dataclasses
import datetime
import os
import pathlib
import re

from . import checks
from .grounding import doc_sha256, ground_all
from .model import ModelError, adapter_info, create_adapter
from .models import ImageFieldConfirmation, parse_extraction, parse_image_field_confirmation
from .pdfdoc import PdfInputError, load_pdf
from .reports import (compute_fingerprint, created_at_utc, file_sha256, make_run_id,
                      persist_report, sanitize_model_config)
from .risks import (RiskDiagnostic, ScopeAssessment, SupersessionResolution,
                    assess_image_candidate, assess_scope_compatibility,
                    detect_explicit_replacements, extract_scope_tokens,
                    incorporate_backstop, parse_image_candidates,
                    promoted_material_fact, resolve_supersession,
                    semantic_split_conflicts)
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
    "material_waived_by_explicit_replacement": "The cited addendum explicitly "
                                               "replaces this requirement; keep the "
                                               "addendum citation with the bid record.",
    "waived_material_requires_explicit_addendum_replacement": "Only an explicit "
                                                              "compatible addendum "
                                                              "replacement can waive "
                                                              "this material; supply "
                                                              "that addendum or the "
                                                              "material, then rerun.",
    "ambiguous_exception_applicability": "Manually verify whether the cited "
                                         "exception applies on the cited pages, "
                                         "then rerun.",
    "ambiguous_condition": "Manually verify whether the cited condition is met "
                           "on the cited pages, then rerun.",
    "unit_incompatible": "Correct the amount unit/currency/period so the bid "
                         "and limit use the same unit, then rerun.",
    "invalid_amount": "Correct the cited amount to a valid positive amount, "
                      "then rerun.",
    "unsupported_unit": "Use a supported amount unit in the cited evidence, "
                        "then rerun.",
    "conflicting_values_in_evidence": "Resolve the conflicting amounts in the "
                                      "cited evidence so one value remains, "
                                      "then rerun.",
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


def _documents_summary(docs, chunks_by_label=None) -> list[dict]:
    chunks_by_label = chunks_by_label or {}
    return [
        {"label": d.label, "role": d.role, "file": d.file_name,
         "pages": len(d.pages),
         "scan_like_pages": [p.page for p in d.pages if p.scan_like],
         "low_text_pages": [p.page for p in d.pages if p.low_text],
         "chunks": list(chunks_by_label.get(d.label, []))}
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
                   reasons=None, extraction=None, complete=False,
                   chunks_by_label=None):
    reasons = reasons if reasons is not None else []
    failures = failures if failures is not None else []
    extraction = extraction if extraction is not None else []
    chunks_by_label = chunks_by_label or {}
    processing = {
        "documents": _documents_summary(docs, chunks_by_label),
        "pages": _pages_summary(docs),
        "extraction": extraction,
        "chunks": [record for doc in docs
                   for record in chunks_by_label.get(doc.label, [])],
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


def _normalize_chunk_records(records) -> list[dict]:
    out: list[dict] = []
    for record in records or ():
        if isinstance(record, dict):
            out.append(dict(record))
        elif hasattr(record, "to_dict"):
            try:
                converted = record.to_dict()
            except Exception:
                continue
            if isinstance(converted, dict):
                out.append(dict(converted))
    return out


def _chunk_records_from_raw(raw, adapter) -> list[dict]:
    if isinstance(raw, dict) and "chunk_records" in raw:
        return _normalize_chunk_records(raw.get("chunk_records"))
    return _normalize_chunk_records(getattr(adapter, "chunk_records", ()))


def _chunk_records_from_error(exc, adapter) -> list[dict]:
    records = _normalize_chunk_records(getattr(exc, "chunk_records", ()))
    if records:
        return records
    return _normalize_chunk_records(getattr(adapter, "chunk_records", ()))


def _parse_as_of(value, diagnostics: list) -> datetime.date | None:
    if value is None:
        return None
    parsed = None
    if isinstance(value, datetime.datetime):
        parsed = value.date()
    elif isinstance(value, datetime.date):
        parsed = value
    elif isinstance(value, str) and value.strip():
        try:
            parsed = datetime.date.fromisoformat(value.strip())
        except ValueError:
            parsed = None
    if parsed is None:
        diagnostics.append(RiskDiagnostic(
            code="invalid_as_of",
            message="as_of must be a date or ISO YYYY-MM-DD date; "
                    "expiry cannot be evaluated without a valid reference date",
            action="supply a valid --as-of date, then re-run"))
    return parsed


def _parse_image_confirmations(raw_confirmations, diagnostics: list):
    parsed = []
    if raw_confirmations is None:
        return parsed
    if not isinstance(raw_confirmations, (list, tuple)):
        diagnostics.append(RiskDiagnostic(
            code="invalid_image_confirmation",
            message="image_confirmations must be a list of bound field confirmations",
            action="fix the confirmation list shape, then re-run"))
        return parsed
    for index, item in enumerate(raw_confirmations):
        if isinstance(item, ImageFieldConfirmation):
            parsed.append(item)
            continue
        if isinstance(item, dict):
            try:
                parsed.append(parse_image_field_confirmation(
                    item, f"image_confirmations[{index}]"))
                continue
            except Exception as exc:
                diagnostics.append(RiskDiagnostic(
                    code="invalid_image_confirmation",
                    message=f"image_confirmations[{index}]: {exc}; confirmation dropped",
                    action="fix the bound confirmation fields, then re-run"))
                continue
        diagnostics.append(RiskDiagnostic(
            code="invalid_image_confirmation",
            message=f"image_confirmations[{index}] must be an object; dropped",
            action="fix the confirmation shape, then re-run"))
    return parsed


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
              extraction_adapter=None, as_of=None,
              image_confirmations=None) -> tuple[dict, int]:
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
        "image_candidates": [],
        "supersession": {},
        "backstop": {},
        "risk_diagnostics": [],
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
    chunks_by_label: dict[str, list[dict]] = {d.label: [] for d in docs}
    raw_candidates_by_label: dict[str, object] = {d.label: [] for d in docs}
    risk_diagnostics: list = []
    parsed_as_of = _parse_as_of(as_of, risk_diagnostics)
    parsed_confirmations = _parse_image_confirmations(
        image_confirmations, risk_diagnostics)
    if adapter is not None:
        for doc in docs:  # main RFP first, then addenda/attachments, then bid
            doc_chunks: list[dict] = []
            doc_raw_candidates: object = []
            doc_rules: list = []
            doc_facts: list = []
            extraction_status = "extracted"
            extraction_reason = None
            try:
                raw = adapter.extract_document(doc)
                doc_chunks = _chunk_records_from_raw(raw, adapter)
                try:
                    doc_rules, doc_facts = parse_extraction(raw)
                except ValueError as exc:
                    extraction_status = "failed"
                    extraction_reason = f"model_output_invalid: {exc}"
                    failures.append({"label": doc.label, "reason": extraction_reason})
                else:
                    if isinstance(raw, dict) and "image_candidates" in raw:
                        doc_raw_candidates = raw.get("image_candidates")
            except ModelError as exc:
                extraction_status = "failed"
                extraction_reason = f"model_extraction_failed: {exc}"
                failures.append({"label": doc.label, "reason": extraction_reason})
                doc_chunks = _chunk_records_from_error(exc, adapter)
                partial = getattr(exc, "partial", None)
                if isinstance(partial, dict) and partial:
                    try:
                        doc_rules, doc_facts = parse_extraction(partial)
                        if "image_candidates" in partial:
                            doc_raw_candidates = partial.get("image_candidates")
                    except Exception:
                        doc_rules, doc_facts = [], []
                        doc_raw_candidates = []
            except ValueError as exc:
                extraction_status = "failed"
                extraction_reason = f"model_output_invalid: {exc}"
                failures.append({"label": doc.label, "reason": extraction_reason})
                doc_chunks = _normalize_chunk_records(
                    getattr(adapter, "chunk_records", ()))
            except Exception as exc:
                # A caller-supplied harness adapter may raise its own
                # exception types; any extraction failure fails closed
                # rather than propagating as a verdict. Built-in
                # adapters keep their existing error surface.
                if extraction_adapter is None:
                    raise
                extraction_status = "failed"
                extraction_reason = f"model_extraction_failed: {exc}"
                failures.append({"label": doc.label, "reason": extraction_reason})
                doc_chunks = _normalize_chunk_records(
                    getattr(adapter, "chunk_records", ()))
            chunks_by_label[doc.label] = doc_chunks
            raw_candidates_by_label[doc.label] = doc_raw_candidates
            extraction_results.append(
                {"label": doc.label, "role": doc.role, "file": doc.file_name,
                 "status": extraction_status, "reason": extraction_reason,
                 "chunks": doc_chunks})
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

    # --- PR3 risk integration: backstop, supersession, image candidates ---
    model_rule_instances = list(rule_instances)
    rfp_docs = [d for d in docs if d.role == "rfp"]
    merge = incorporate_backstop(model_rule_instances, rfp_docs)
    risk_diagnostics.extend(merge.diagnostics)
    _pre_rules, _pre_semantic_conflicts = semantic_split_conflicts(merge.instances)
    pre_supersession_rules = list(_pre_rules)

    resolution = SupersessionResolution()
    claims: tuple = ()
    main_doc = docs_by_label.get("rfp")
    addendum_docs_list = [d for d in docs if d.label.startswith("addendum")]
    if main_doc is not None and addendum_docs_list:
        bid_doc_for_lot = next((d for d in docs if d.role == "bid"), None)
        bid_lot = (extract_scope_tokens(bid_doc_for_lot).lot
                   if bid_doc_for_lot is not None else None)
        supplied_addenda = ((scope.get("diagnostics") or {}).get("supplied") or {}
                            ).get("addenda") or []
        supplied_sha_by_label = {
            entry.get("label"): entry.get("sha256")
            for entry in supplied_addenda if isinstance(entry, dict)}
        collected: list = []
        scope_by_label: dict = {}
        for add_doc in addendum_docs_list:
            assessment = assess_scope_compatibility(main_doc, add_doc)
            if "duplicate_supplied_version" in (scope.get("reasons") or []):
                assessment = dataclasses.replace(assessment, status="unknown")
            else:
                supplied_sha = supplied_sha_by_label.get(add_doc.label)
                if supplied_sha is not None and supplied_sha != doc_sha256(add_doc):
                    assessment = dataclasses.replace(assessment, status="unknown")
                else:
                    add_lot = extract_scope_tokens(add_doc).lot
                    if add_lot and bid_lot and add_lot != bid_lot:
                        assessment = dataclasses.replace(
                            assessment, status="incompatible")
            scope_by_label[add_doc.label] = assessment
            collected.extend(detect_explicit_replacements(
                add_doc, main_doc, main_rules=pre_supersession_rules,
                scope_assessment=assessment))
        claims = tuple(collected)
    if claims:
        resolution = resolve_supersession(
            merge.instances, claims, main_doc, docs_by_label,
            scope_by_label=scope_by_label)
        risk_diagnostics.extend(resolution.diagnostics)
        final_rule_instances = list(resolution.instances)
    else:
        final_rule_instances = list(merge.instances)
    _semantic_rules, semantic_conflicts = semantic_split_conflicts(final_rule_instances)
    rules = list(_semantic_rules)
    conflict_rule_ids = frozenset(
        set(merge.conflict_rule_ids) | set(resolution.conflict_rule_ids)
        | set(semantic_conflicts))

    # Image candidates: parse at the boundary, assess against grounded
    # supporting text, and only then consider promotion into facts.
    candidate_assessments = []
    parse_diagnostics: list = []
    # Supporting text must state the candidate's field values on the bid
    # side; tender rule evidence only states what is required, so it can
    # never support an image field.
    supporting_instances = [
        (evidence, src_doc)
        for item, src_doc in fact_instances
        for evidence in (item.evidence or ())
    ]
    for doc in docs:
        raw_list = raw_candidates_by_label.get(doc.label, [])
        candidates, diags = parse_image_candidates(raw_list, doc)
        parse_diagnostics.extend(diags)
        for candidate in candidates:
            assessment = assess_image_candidate(
                candidate, doc, supporting_instances=supporting_instances,
                confirmations=parsed_confirmations, as_of=parsed_as_of)
            candidate_assessments.append((assessment, candidate, doc))
    risk_diagnostics.extend(parse_diagnostics)
    for assessment, _candidate, _doc in candidate_assessments:
        risk_diagnostics.extend(assessment.diagnostics)
    for assessment, candidate, doc in candidate_assessments:
        if doc.role != "bid":
            continue
        promoted = promoted_material_fact(assessment, candidate)
        if promoted is None:
            continue
        existing_index = None
        for idx, (fact, _src) in enumerate(fact_instances):
            if (fact.kind == "material_presence"
                    and fact.material_key == promoted.material_key):
                existing_index = idx
                break
        if existing_index is not None:
            if fact_instances[existing_index][0].present is not None:
                continue
            fact_instances.insert(existing_index, (promoted, doc))
        else:
            fact_instances.append((promoted, doc))

    facts, conflict_fact_ids = _split_conflicts(fact_instances)
    rejected: list[dict] = []
    grounded_rules = ground_all(final_rule_instances, rejected, "rule") \
        if final_rule_instances else {}
    grounded_facts = ground_all(fact_instances, rejected, "fact") \
        if fact_instances else {}
    findings = checks.evaluate(rules, facts, grounded_rules, grounded_facts,
                               conflict_rule_ids, conflict_fact_ids)
    supersession_records_by_id = {
        record.target_rule_id: record.to_dict()
        for record in resolution.records}
    finding_dicts = []
    for finding in findings:
        data = finding.to_dict()
        if finding.rule_id in supersession_records_by_id:
            details = data.get("details")
            if not isinstance(details, dict):
                details = {}
                data["details"] = details
            details["supersession"] = supersession_records_by_id[finding.rule_id]
        data["next_action"] = _next_action(data)
        finding_dicts.append(data)

    findings_counts = {"pass": 0, "fail": 0, "unknown": 0,
                       "out_of_scope": 0, "not_applicable": 0}
    for finding in findings:
        findings_counts[finding.status] = findings_counts.get(finding.status, 0) + 1

    all_chunk_records = [record for doc_records in chunks_by_label.values()
                         for record in doc_records]
    chunk_failed = any(record.get("status") == "failed" for record in all_chunk_records)
    scan_render_failed = any(record.get("scan_render_failures")
                             for record in all_chunk_records)
    image_candidate_unsupported = bool(parse_diagnostics)

    reasons: list[str] = []
    if failures:
        reasons.append("model_failure")
    if chunk_failed:
        reasons.append("model_chunk_failed")
    if scan_render_failed:
        reasons.append("scan_render_failed")
    if image_candidate_unsupported:
        reasons.append("image_candidate_unsupported")
    if not model_rule_instances:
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
          or failures or rejected or not model_rule_instances
          or conflict_rule_ids or conflict_fact_ids
          or chunk_failed or scan_render_failed or image_candidate_unsupported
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
        chunks_by_label=chunks_by_label,
    )

    deduped_diagnostics: list[dict] = []
    seen_diagnostics: set = set()
    for diagnostic in risk_diagnostics:
        data = diagnostic.to_dict() if hasattr(diagnostic, "to_dict") else dict(diagnostic)
        key = (data.get("code"), data.get("message"), data.get("action"))
        if key in seen_diagnostics:
            continue
        seen_diagnostics.add(key)
        deduped_diagnostics.append(data)

    report.update({
        "findings": finding_dicts,
        "image_candidates": [item.to_dict()
                             for item, _cand, _doc in candidate_assessments],
        "supersession": resolution.to_dict(),
        "backstop": merge.to_dict(),
        "risk_diagnostics": deduped_diagnostics,
        "rejected_evidence": rejected,
        "errors": [{"path": s["path"], "reason": "source_changed_during_run"}
                   for s in changed_sources],
        "coverage": coverage,
        "processing": processing,
        "scope": scope,
    })
    return _finish(status)
