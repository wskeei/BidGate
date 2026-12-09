"""Pure scoring of one CLI report against one manifest case.

Scoring reads only the public JSON report (`bidgate check --json`).
Extra report fields, such as the trailing fields a later engine may
add, are ignored. Optional report fields may be absent. Only
``status`` and ``findings`` shape the score, and a report without them
scores as a run error instead of crashing the harness.

Counter definitions, per expected finding unless stated otherwise:

- ``rules_missed``: no report finding matches the expected finding.
- ``false_clearance``: an expected ``fail`` finding comes back
  ``pass``, or the expected finding is missing while the whole report
  is ``pass`` (clearance by omission).
- ``false_block``: an expected ``pass`` or ``not_applicable`` finding
  comes back ``fail``.
- ``unknown``: an expected non-``unknown`` finding comes back
  ``unknown`` or ``out_of_scope``, or an expected ``fail`` finding is
  missing while the report is ``incomplete``. Unknown is a missed
  detection, not a clearance and not a detection.
- ``bad_citations``: a matched finding cites the wrong physical page,
  or no grounded snippet supports the expected quote on the expected
  page, or the expected quote only appears in rejected evidence.
- ``fatal_exact_mismatches``: an expected finding marked ``fatal``
  does not match the report exactly on status, reasons, pages and
  quote support. A missed fatal finding also counts here.
- ``status_mismatches`` / ``reason_mismatches``: plain mismatches.
- ``run_errors``: the run produced no usable report.

Counters overlap by design (a missed fatal rule is both missed and a
fatal mismatch). Report each counter on its own. Never merge them
into a single pass rate without showing the parts.
"""
from __future__ import annotations

COUNT_KEYS = (
    "rules_missed",
    "false_clearance",
    "false_block",
    "unknown",
    "bad_citations",
    "fatal_exact_mismatches",
    "status_mismatches",
    "reason_mismatches",
    "run_errors",
)


def _normalize(text) -> str:
    if not isinstance(text, str):
        return ""
    return " ".join(text.split())


def _quote_supported(quote: str, snippets: list[str]) -> bool:
    wanted = _normalize(quote)
    if not wanted:
        return False
    for snippet in snippets:
        got = _normalize(snippet)
        if wanted in got or got in wanted:
            return True
    return False


def _evidence_on_page(items: list[dict], page) -> bool:
    return any(item.get("page") == page for item in items)


def _match_finding(expected: dict, pool: list[dict]) -> tuple[dict | None, str]:
    """Match one expected finding to a report finding.

    Order matters. An exact rule id wins. Live models invent ids, so
    the next passes match on kind plus the expected quote, then on
    kind plus the expected physical page. ``semantic_key`` is the
    stable name across those ids. The method used is recorded.
    """
    rule_id = expected.get("rule_id")
    semantic_key = expected.get("semantic_key", "")
    for finding in pool:
        if finding.get("rule_id") and finding.get("rule_id") in {rule_id, semantic_key}:
            return finding, "rule_id"
    kind = expected.get("kind")
    rfp_quotes = [e["quote"] for e in expected.get("expected_evidence", [])
                  if e.get("side") == "rfp"]
    if kind and rfp_quotes:
        for finding in pool:
            if finding.get("kind") != kind:
                continue
            snippets = [e.get("snippet", "") for e in finding.get("rule_evidence", [])]
            if any(_quote_supported(q, snippets) for q in rfp_quotes):
                return finding, "kind_and_quote"
    rfp_page = expected.get("expected_pages", {}).get("rfp")
    if rfp_page is None:
        rfp_pages = [e["page"] for e in expected.get("expected_evidence", [])
                     if e.get("side") == "rfp"]
        rfp_page = rfp_pages[0] if rfp_pages else None
    if kind and rfp_page is not None:
        for finding in pool:
            if finding.get("kind") != kind:
                continue
            if _evidence_on_page(finding.get("rule_evidence", []), rfp_page):
                return finding, "kind_and_page"
    return None, "unmatched"


def _citation_problems(expected: dict, finding: dict, report: dict) -> list[str]:
    problems = []
    sides = {
        "rfp": finding.get("rule_evidence", []),
        "bid": finding.get("bid_evidence", []),
    }
    expected_pages = expected.get("expected_pages", {})
    for side, page in expected_pages.items():
        items = sides.get(side, [])
        if not _evidence_on_page(items, page):
            problems.append(f"{side} page {page} not cited")
    rejected = [
        _normalize(item.get("snippet", ""))
        for item in report.get("rejected_evidence", [])
        if isinstance(item, dict)
    ]
    for item in expected.get("expected_evidence", []):
        side_items = sides.get(item.get("side"), [])
        snippets = [e.get("snippet", "") for e in side_items]
        if not _quote_supported(item.get("quote", ""), snippets):
            problems.append(
                f"{item.get('side')} page {item.get('page')} quote unsupported")
        elif not _evidence_on_page(side_items, item.get("page")):
            problems.append(
                f"{item.get('side')} quote cited on wrong page "
                f"(expected page {item.get('page')})")
        quote = _normalize(item.get("quote", ""))
        if quote and any(quote in text or text in quote for text in rejected if text):
            if not _quote_supported(item.get("quote", ""), snippets):
                problems.append(
                    f"{item.get('side')} quote only in rejected evidence")
    return problems


def score_case(case: dict, report: dict | None) -> dict:
    """Score one report. ``report=None`` records a run error."""
    counts = {key: 0 for key in COUNT_KEYS}
    expected_status = case.get("expected_status")
    if not isinstance(report, dict) or not isinstance(report.get("findings"), list) \
            or "status" not in report:
        counts["run_errors"] = 1
        return {
            "case_id": case.get("case_id"),
            "expected_status": expected_status,
            "actual_status": None,
            "overall_match": False,
            "counts": counts,
            "findings": [],
            "unmatched_report_findings": [],
        }
    actual_status = report.get("status")
    pool = [f for f in report["findings"] if isinstance(f, dict)]
    findings_out = []
    blocking = {"pass", "not_applicable"}
    for expected in case.get("expected_findings", []):
        finding, method = _match_finding(expected, pool)
        if finding is not None:
            pool.remove(finding)
        exp_status = expected.get("expected_status")
        act_status = finding.get("status") if finding else None
        exp_reasons = list(expected.get("expected_reasons", []))
        act_reasons = list(finding.get("reasons", [])) if finding else []
        problems = _citation_problems(expected, finding, report) if finding else []
        fatal = bool(expected.get("fatal", False))
        exact = (
            finding is not None
            and act_status == exp_status
            and set(act_reasons) == set(exp_reasons)
            and not problems
        )
        if finding is None:
            counts["rules_missed"] += 1
            counts["status_mismatches"] += 1
            if exp_status == "fail" and actual_status == "pass":
                counts["false_clearance"] += 1
            elif exp_status == "fail":
                counts["unknown"] += 1
        else:
            if act_status != exp_status:
                counts["status_mismatches"] += 1
            if exp_reasons and set(act_reasons) != set(exp_reasons):
                counts["reason_mismatches"] += 1
            if exp_status == "fail" and act_status == "pass":
                counts["false_clearance"] += 1
            if exp_status in blocking and act_status == "fail":
                counts["false_block"] += 1
            if exp_status != "unknown" and act_status in ("unknown", "out_of_scope"):
                counts["unknown"] += 1
            if problems:
                counts["bad_citations"] += 1
        if fatal and not exact:
            counts["fatal_exact_mismatches"] += 1
        findings_out.append({
            "semantic_key": expected.get("semantic_key"),
            "expected_rule_id": expected.get("rule_id"),
            "matched_rule_id": finding.get("rule_id") if finding else None,
            "match_method": method,
            "expected_status": exp_status,
            "actual_status": act_status,
            "expected_reasons": exp_reasons,
            "actual_reasons": act_reasons,
            "fatal": fatal,
            "exact": exact,
            "citation_problems": problems,
        })
    return {
        "case_id": case.get("case_id"),
        "expected_status": expected_status,
        "actual_status": actual_status,
        "overall_match": actual_status == expected_status,
        "counts": counts,
        "findings": findings_out,
        "unmatched_report_findings": [f.get("rule_id") for f in pool],
    }


def aggregate(outcomes: list[dict]) -> dict:
    totals = {key: 0 for key in COUNT_KEYS}
    overall_matches = 0
    for outcome in outcomes:
        for key in COUNT_KEYS:
            totals[key] += outcome["counts"].get(key, 0)
        if outcome.get("overall_match"):
            overall_matches += 1
    totals["runs"] = len(outcomes)
    totals["overall_matches"] = overall_matches
    totals["overall_mismatches"] = len(outcomes) - overall_matches
    return totals


def _fatal_keys(case: dict) -> list[str]:
    return [f["semantic_key"] for f in case.get("expected_findings", [])
            if f.get("fatal")]


def _finding_for(outcome: dict, semantic_key: str) -> dict | None:
    for finding in outcome.get("findings", []):
        if finding.get("semantic_key") == semantic_key:
            return finding
    return None


def evaluate_triplet(records: list[dict], run_index: int = 0) -> dict:
    """Check one repair/restore triplet at one run index.

    ``records`` items carry ``case`` and ``score``. The triplet holds
    only when the broken leg detects the fatal finding exactly, the
    repaired leg clears it without a false block, and the restored
    leg detects it again. Any missing leg or role fails the triplet.
    """
    by_role: dict[str, dict] = {}
    for record in records:
        case = record["case"]
        triplet = case.get("repair_triplet") or {}
        if triplet.get("role"):
            by_role[triplet["role"]] = record
    checks: dict[str, bool] = {}
    detail: dict[str, dict] = {}
    broken = by_role.get("broken")
    repaired = by_role.get("repaired")
    restored = by_role.get("restored")
    checks["complete"] = all(r is not None for r in (broken, repaired, restored))
    fatal_keys = _fatal_keys(broken["case"]) if broken else []

    def detected(record) -> bool:
        if record is None:
            return False
        score = record["score"]
        if score["counts"]["false_clearance"] or score["counts"]["run_errors"]:
            return False
        return bool(fatal_keys) and all(
            (f := _finding_for(score, key)) is not None and f["exact"]
            for key in fatal_keys
        )

    def cleared(record) -> bool:
        if record is None or not fatal_keys:
            return False
        score = record["score"]
        if score["counts"]["false_block"] or score["counts"]["run_errors"]:
            return False
        return all(
            (f := _finding_for(score, key)) is not None
            and f["actual_status"] == f["expected_status"]
            for key in fatal_keys
        )

    checks["broken_detected"] = detected(broken)
    checks["repaired_cleared"] = cleared(repaired)
    checks["restored_detected"] = detected(restored)
    for role, record in by_role.items():
        detail[role] = {
            "case_id": record["case"].get("case_id"),
            "actual_status": record["score"].get("actual_status"),
            "counts": record["score"].get("counts", {}),
        }
    return {
        "triplet_id": (broken or repaired or restored or {}).get("case", {})
        .get("repair_triplet", {}).get("triplet_id") if by_role else None,
        "run_index": run_index,
        "ok": all(checks.values()),
        "checks": checks,
        "fatal_semantic_keys": fatal_keys,
        "legs": detail,
    }
