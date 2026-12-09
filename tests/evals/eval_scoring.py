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
- ``false_block``: an expected ``pass``, ``not_applicable`` or
  ``out_of_scope`` finding comes back ``fail``.
- ``overall_false_clearance``: once per run. The case expects overall
  ``fail`` but the report status is ``pass``. This is distinct from
  the per-rule ``false_clearance`` count above.
- ``overall_false_block``: once per run. The case expects overall
  ``pass`` but the report status is ``fail``. This is distinct from
  the per-rule ``false_block`` count above.
- ``unknown``: an expected definite finding (``pass``, ``fail`` or
  ``not_applicable``) comes back ``unknown`` or ``out_of_scope``, or
  an expected ``fail`` finding comes back ``not_applicable`` (an
  incorrect exemption is a missed detection, not a clearance), or an
  expected ``fail`` finding is missing while the report is not
  ``pass``. Unknown is a missed detection, not a clearance and not a
  detection. An expected ``out_of_scope`` finding that comes back
  ``out_of_scope`` matches and is not unknown.
- ``bad_citations``: a matched finding has no single evidence item
  that, on the correct side and source, on the expected physical
  page, carries the full normalized expected quote inside a nonempty
  snippet, or the expected quote only appears in rejected evidence.
  A quote on the wrong page plus unrelated text on the right page
  does not count. An abbreviated snippet that is only part of the
  expected quote does not count. An expected evidence item marked
  ``expected_disposition: rejected`` is a negative control instead:
  it is satisfied by a rejected-evidence entry from the same source
  on the expected page (matching the named reason and owner when the
  manifest names them), or by a recorded scan diagnostic for that
  page and side. The rule-side anchor on such a finding stays strict.
  Only items explicitly marked rejected get this treatment, so real
  unexpected citation errors still count.
- ``fatal_exact_mismatches``: an expected finding marked ``fatal``
  does not match the report exactly on status, reasons, pages,
  quote support and, when the manifest names an explicit
  ``rule_id``, that exact rule id. An alternate finding matched for
  diagnosis (by ``semantic_key``, or by kind plus a grounded quote)
  never satisfies the fatal exact gate when an explicit id is
  present and differs. A missed fatal finding also counts here.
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
    "overall_false_clearance",
    "overall_false_block",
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


def _quote_in_snippet(quote, snippet) -> bool:
    """True only when the full normalized quote sits in a nonempty snippet."""
    wanted = _normalize(quote)
    got = _normalize(snippet)
    return bool(wanted and got and wanted in got)


def _quote_supported(quote: str, snippets: list[str]) -> bool:
    return any(_quote_in_snippet(quote, snippet) for snippet in snippets)


def _basename(value: str) -> str:
    return value.replace("\\", "/").rstrip("/").rsplit("/", 1)[-1]


def _wanted_file(expected_item: dict) -> str | None:
    for key in ("file", "source_file", "source"):
        value = expected_item.get(key)
        if isinstance(value, str) and value.strip():
            return value
    return None


def _source_matches(item, side, wanted_file: str | None = None) -> bool:
    """Same source identity: right bucket role, and right file if named."""
    if not isinstance(item, dict):
        return False
    role = item.get("role")
    if isinstance(role, str) and role.strip() and role != side:
        return False
    if wanted_file:
        got = item.get("file") or item.get("source_file") or item.get("source")
        if not isinstance(got, str) or not got.strip():
            return False
        if _basename(got) != _basename(wanted_file):
            return False
    return True


def _side_items(finding: dict, side) -> list:
    key = {"rfp": "rule_evidence", "bid": "bid_evidence"}.get(side)
    if key is None:
        return []
    items = finding.get(key, [])
    return items if isinstance(items, list) else []


def _grounded_on_page_source(side_items: list, expected_item: dict) -> bool:
    """One item must carry the full quote, on that page, from that source."""
    side = expected_item.get("side")
    page = expected_item.get("page")
    wanted_file = _wanted_file(expected_item)
    for item in side_items:
        if not _source_matches(item, side, wanted_file):
            continue
        if item.get("page") != page:
            continue
        if _quote_in_snippet(expected_item.get("quote", ""), item.get("snippet", "")):
            return True
    return False


def _scan_diagnostic_matches(expected_item: dict, report: dict) -> bool:
    coverage = report.get("coverage")
    if not isinstance(coverage, dict):
        return False
    docs = coverage.get("documents")
    if not isinstance(docs, list):
        return False
    side = expected_item.get("side")
    wanted_file = _wanted_file(expected_item)
    for doc in docs:
        if not isinstance(doc, dict):
            continue
        role = doc.get("role")
        label = doc.get("label")
        if isinstance(role, str) and role.strip():
            if role != side:
                continue
        elif label != side and not (
                side == "rfp" and isinstance(label, str)
                and label.startswith("addendum")):
            continue
        if wanted_file:
            got = doc.get("file") or doc.get("source_file")
            if not isinstance(got, str) or _basename(got) != _basename(wanted_file):
                continue
        scan_pages = doc.get("scan_like_pages") or doc.get("scan_pages") or []
        if isinstance(scan_pages, list) and expected_item.get("page") in scan_pages:
            return True
    return False


def _rejected_satisfied(expected_item: dict, report: dict) -> bool:
    """Negative-control check for an item marked expected rejected.

    The rejected attempt must come from the same source on the same
    page. When the manifest names a reason or an owner, the rejected
    entry must match them. The rejected snippet text itself may be a
    fabricated attempt that differs from the gold quote, so a named
    reason or owner ties the entry to this item in that case. Without
    either name, the full gold quote in the rejected snippet is
    required. A scan diagnostic for the page and side also satisfies
    the item when no rejected entry carries the quote on that page.
    """
    side = expected_item.get("side")
    page = expected_item.get("page")
    wanted_file = _wanted_file(expected_item)
    named_reason = expected_item.get("expected_rejected_reason")
    named_owner = expected_item.get("expected_rejected_owner_id")
    rejected_raw = report.get("rejected_evidence", [])
    rejected_items = [
        item for item in (rejected_raw if isinstance(rejected_raw, list) else [])
        if isinstance(item, dict)
    ]

    def base_matches(item: dict) -> bool:
        return (_source_matches(item, side, wanted_file)
                and item.get("page") == page)

    def names_match(item: dict) -> bool:
        if named_reason and item.get("reason") != named_reason:
            return False
        if named_owner and item.get("owner_id") != named_owner:
            return False
        return True

    quote_page = [
        item for item in rejected_items
        if base_matches(item)
        and _quote_in_snippet(expected_item.get("quote", ""), item.get("snippet", ""))
    ]
    if any(names_match(item) for item in quote_page):
        return True
    if (named_reason or named_owner) and any(
            base_matches(item) and names_match(item)
            for item in rejected_items):
        return True
    if not quote_page and _scan_diagnostic_matches(expected_item, report):
        return True
    return False


def _match_finding(expected: dict, pool: list[dict]) -> tuple[dict | None, str]:
    """Match one expected finding to a report finding.

    Order matters. An explicit ``rule_id`` wins. Next, ``semantic_key``
    matches a finding carrying that id. Next, kind plus a grounded
    expected quote matches: the quote must sit in a nonempty snippet
    on the expected page from the expected source side. There is no
    fallback on kind plus page alone, so an unrelated same-kind clause
    on the same page is a miss. The method used is recorded. A match
    found below the explicit-id step is diagnostic only; it never
    satisfies the fatal exact gate when an explicit id was expected.
    """
    rule_id = expected.get("rule_id")
    semantic_key = expected.get("semantic_key", "")
    if rule_id:
        for finding in pool:
            if finding.get("rule_id") == rule_id:
                return finding, "rule_id"
    if semantic_key:
        for finding in pool:
            if finding.get("rule_id") == semantic_key:
                return finding, "semantic_key"
    kind = expected.get("kind")
    if kind:
        evidence_items = [
            e for e in expected.get("expected_evidence", [])
            if isinstance(e, dict)
        ]
        rfp_items = [e for e in evidence_items if e.get("side") == "rfp"]
        candidates = rfp_items if rfp_items else evidence_items
        for finding in pool:
            if finding.get("kind") != kind:
                continue
            for item in candidates:
                if _grounded_on_page_source(
                        _side_items(finding, item.get("side")), item):
                    return finding, "kind_and_quote"
    return None, "unmatched"


def _citation_problems(expected: dict, finding: dict, report: dict) -> list[str]:
    problems = []
    sides = {
        "rfp": _side_items(finding, "rfp"),
        "bid": _side_items(finding, "bid"),
    }
    expected_pages = expected.get("expected_pages", {})
    if not isinstance(expected_pages, dict):
        expected_pages = {}
    evidence_items = [
        e for e in expected.get("expected_evidence", [])
        if isinstance(e, dict)
    ]
    covered = {(e.get("side"), e.get("page")) for e in evidence_items}
    for side, page in expected_pages.items():
        if (side, page) in covered:
            continue
        items = sides.get(side, [])
        if not any(
                _source_matches(item, side) and item.get("page") == page
                for item in items):
            problems.append(f"{side} page {page} not cited")
    rejected_raw = report.get("rejected_evidence", [])
    rejected = [
        _normalize(item.get("snippet", ""))
        for item in (rejected_raw if isinstance(rejected_raw, list) else [])
        if isinstance(item, dict)
    ]
    for item in evidence_items:
        side = item.get("side")
        if item.get("expected_disposition") == "rejected":
            if not _rejected_satisfied(item, report):
                problems.append(
                    f"{side} page {item.get('page')} expected rejected "
                    "evidence not recorded")
            continue
        if _grounded_on_page_source(sides.get(side, []), item):
            continue
        wanted = _normalize(item.get("quote", ""))
        if wanted and any(wanted in text for text in rejected if text):
            problems.append(
                f"{side} page {item.get('page')} quote only in rejected evidence")
        else:
            problems.append(
                f"{side} page {item.get('page')} quote unsupported "
                "on expected page/source")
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
            "case_kind": case.get("case_kind", "standard"),
            "expected_status": expected_status,
            "actual_status": None,
            "overall_match": False,
            "counts": counts,
            "findings": [],
            "unmatched_report_findings": [],
        }
    actual_status = report.get("status")
    if expected_status == "fail" and actual_status == "pass":
        counts["overall_false_clearance"] = 1
    if expected_status == "pass" and actual_status == "fail":
        counts["overall_false_block"] = 1
    pool = [f for f in report["findings"] if isinstance(f, dict)]
    findings_out = []
    blocking = {"pass", "not_applicable", "out_of_scope"}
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
        exp_rule_id = expected.get("rule_id")
        rule_id_exact = bool(finding) and (
            not exp_rule_id or finding.get("rule_id") == exp_rule_id)
        exact = (
            finding is not None
            and act_status == exp_status
            and set(act_reasons) == set(exp_reasons)
            and not problems
            and rule_id_exact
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
            if exp_status not in ("unknown", "out_of_scope") \
                    and act_status in ("unknown", "out_of_scope"):
                counts["unknown"] += 1
            if exp_status == "fail" and act_status == "not_applicable":
                counts["unknown"] += 1
            if problems:
                counts["bad_citations"] += 1
        if fatal and not exact:
            counts["fatal_exact_mismatches"] += 1
        findings_out.append({
            "semantic_key": expected.get("semantic_key"),
            "expected_rule_id": exp_rule_id,
            "matched_rule_id": finding.get("rule_id") if finding else None,
            "rule_id_exact": rule_id_exact,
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
        "case_kind": case.get("case_kind", "standard"),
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
        counts = score.get("counts") or {}
        if counts.get("false_clearance") or counts.get("overall_false_clearance") \
                or counts.get("run_errors"):
            return False
        return bool(fatal_keys) and all(
            (f := _finding_for(score, key)) is not None and f["exact"]
            for key in fatal_keys
        )

    def cleared(record) -> bool:
        if record is None or not fatal_keys:
            return False
        score = record["score"]
        counts = score.get("counts") or {}
        if counts.get("false_block") or counts.get("overall_false_block") \
                or counts.get("run_errors"):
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
