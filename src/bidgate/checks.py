"""Deterministic checks over typed rules/facts. Pure functions.

A check is green only with grounded evidence. Anything missing,
ambiguous, ungroundable, unit-incompatible, or unsupported becomes
unknown/out_of_scope here and can never roll up to an overall pass.
"""
from __future__ import annotations

from decimal import Decimal

from .models import Fact, Finding, Rule

CURRENCY_ALIASES = {
    "CNY": "CNY", "RMB": "CNY", "人民币": "CNY", "元": "CNY",
    "USD": "USD", "美元": "USD",
}


class UnitIncompatible(ValueError):
    pass


def normalize_amount(amount: Decimal | None, unit: str | None,
                       currency: str | None) -> tuple[Decimal, str, str]:
    """Return (base_amount, currency, period) or raise UnitIncompatible."""
    if amount is None or not unit:
        raise UnitIncompatible("amount/unit missing")
    u = unit.replace(" ", "")
    factor = Decimal(10000) if "万" in u else Decimal(1)
    if "/年" in u or u.endswith("年") or "每年" in u:
        period = "year"
    elif "/月" in u or "每月" in u:
        period = "month"
    elif "/" in u:
        period = u.split("/", 1)[1]
    else:
        period = "total"
    cur_raw = (currency or "").strip()
    if not cur_raw and "元" in u:
        cur_raw = "CNY"
    cur = CURRENCY_ALIASES.get(cur_raw.upper(), cur_raw.upper())
    if not cur:
        raise UnitIncompatible("currency missing")
    return amount * factor, cur, period


def _finding(rule: Rule, status: str, reasons: list[str],
             rule_ev: list[dict], bid_ev: list[dict] | None = None,
             details: dict | None = None) -> Finding:
    return Finding(rule_id=rule.id, kind=rule.kind, status=status,
                   mandatory=rule.mandatory, reasons=reasons,
                   rule_evidence=rule_ev, bid_evidence=bid_ev or [],
                   details=details or {})


def _fact_for_material(facts: list[Fact], material_key: str | None) -> Fact | None:
    for fact in facts:
        if fact.kind == "material_presence" and fact.material_key == material_key:
            return fact
    return None


def evaluate(rules: list[Rule], facts: list[Fact],
             grounded_rules: dict[str, list[dict]],
             grounded_facts: dict[str, list[dict]]) -> list[Finding]:
    findings: list[Finding] = []
    for rule in sorted(rules, key=lambda r: r.id):
        rule_ev = grounded_rules.get(rule.id, [])
        if not rule_ev:
            findings.append(_finding(rule, "unknown",
                                     ["rule_evidence_not_grounded"], rule_ev))
            continue
        if rule.kind == "unsupported_check":
            findings.append(_finding(rule, "out_of_scope",
                                     ["unsupported_check_in_mvp"], rule_ev))
            continue
        if rule.kind == "price_limit":
            findings.append(_eval_price(rule, facts, rule_ev, grounded_facts))
        elif rule.kind in ("required_material", "conditional_material"):
            findings.append(_eval_material(rule, facts, rule_ev, grounded_facts))
        else:  # pragma: no cover - kinds are validated at parse time
            findings.append(_finding(rule, "unknown", ["unknown_rule_kind"], rule_ev))
    return findings


def _eval_price(rule, facts, rule_ev, grounded_facts) -> Finding:
    fact = next((f for f in facts if f.kind == "bid_price"), None)
    if fact is None:
        return _finding(rule, "unknown", ["missing_bid_price_fact"], rule_ev)
    bid_ev = grounded_facts.get(fact.id, [])
    if not bid_ev:
        return _finding(rule, "unknown", ["fact_evidence_not_grounded"], rule_ev)
    try:
        limit, limit_cur, limit_period = normalize_amount(rule.amount, rule.unit, rule.currency)
        bid, bid_cur, bid_period = normalize_amount(fact.amount, fact.unit, fact.currency)
    except UnitIncompatible:
        return _finding(rule, "unknown", ["unit_incompatible"], rule_ev, bid_ev)
    details = {
        "limit_base_amount": str(limit), "bid_base_amount": str(bid),
        "currency": limit_cur, "period": limit_period,
    }
    if limit_cur != bid_cur or limit_period != bid_period:
        return _finding(rule, "unknown", ["unit_incompatible"], rule_ev, bid_ev, details)
    if bid > limit:
        return _finding(rule, "fail", ["price_exceeds_limit"], rule_ev, bid_ev, details)
    return _finding(rule, "pass", [], rule_ev, bid_ev, details)


def _eval_material(rule, facts, rule_ev, grounded_facts) -> Finding:
    fact = _fact_for_material(facts, rule.material_key)
    if fact is None:
        return _finding(rule, "unknown", ["missing_material_fact"], rule_ev)
    bid_ev = grounded_facts.get(fact.id, [])
    if not bid_ev:
        return _finding(rule, "unknown", ["fact_evidence_not_grounded"], rule_ev, bid_ev)
    if rule.kind == "required_material":
        if fact.exception_applies is True:
            return _finding(rule, "not_applicable", ["exception_applies"], rule_ev, bid_ev)
        if rule.exception_key and fact.exception_applies is None:
            return _finding(rule, "unknown",
                            ["ambiguous_exception_applicability"], rule_ev, bid_ev)
    else:  # conditional_material
        if fact.condition_met is None:
            return _finding(rule, "unknown", ["ambiguous_condition"], rule_ev, bid_ev)
        if fact.condition_met is False:
            return _finding(rule, "not_applicable", ["condition_not_met"], rule_ev, bid_ev)
    if fact.present is True:
        return _finding(rule, "pass", [], rule_ev, bid_ev)
    if fact.present is False:
        reason = ("missing_required_material" if rule.kind == "required_material"
                  else "missing_conditional_material")
        return _finding(rule, "fail", [reason], rule_ev, bid_ev)
    return _finding(rule, "unknown", ["ambiguous_material_presence"], rule_ev, bid_ev)
