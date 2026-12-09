"""Deterministic checks over typed rules/facts. Pure functions.

A check is green only with grounded evidence. For prices, the numeric
value must be established from the grounded snippet text itself (an
eligible label plus a supported amount+unit) and agree with the model
claim; model-asserted amounts alone are never trusted. Anything missing,
ambiguous, conflicting, invalid, unit-incompatible, or unsupported becomes
unknown/out_of_scope here and can never roll up to an overall pass.
"""
from __future__ import annotations

import re
from decimal import Decimal

from .models import Fact, Finding, Rule

CURRENCY_ALIASES = {
    "CNY": "CNY", "RMB": "CNY", "人民币": "CNY",
    "USD": "USD", "美元": "USD",
}

# Supported units only: CNY amounts (元/万元/人民币/aliases) and USD amounts,
# each with an optional /年, /月, /year, /month period.
_UNIT_RE = re.compile(
    r"^(万元|万|人民币元|人民币|元|CNY|RMB|美元|USD)"
    r"(?:/(年|月|year|month))?$",
    re.IGNORECASE,
)

# Numbers in evidence snippets, with an immediately following unit when present.
_SNIPPET_AMOUNT_RE = re.compile(
    r"(?P<num>\d{1,3}(?:,\d{3})+(?:\.\d+)?|\d+(?:\.\d+)?)"
    r"(?P<unit>万元/年|万元/月|元/年|元/月|美元/年|美元/月|万元|元|美元|CNY/year|CNY/month|USD/year|USD/month)?"
)

RULE_PRICE_LABELS = ("最高限价", "投标限价", "限价", "控制价", "预算金额")
FACT_PRICE_LABELS = ("投标总价", "投标报价", "投标金额", "合同金额", "总价", "报价", "金额", "价格")

# Explicit authorization status fields only, as in the fixture header line
# "授权书：未提供". Tender policy such as "若未提供授权书，将作废标" has the
# words in the opposite order and carries no such field, so it is not a
# factual absence statement about this bid.
_AUTH_NOT_PROVIDED_RE = re.compile(
    r"授权(?:委托)?书\s*[:：]\s*未(?:提供|提交|附|包含)")
_AUTH_PROVIDED_RE = re.compile(
    r"授权(?:委托)?书\s*[:：]\s*已(?:提供|提交|附|包含)")
_POLICY_CONTEXT_RE = re.compile(
    r"若|如果|招标文件|采购文件|投标人须知|废标|投标无效|“|「|『|《")


class UnitIncompatible(ValueError):
    pass


def normalize_amount(amount: Decimal | None, unit: str | None,
                       currency: str | None) -> tuple[Decimal, str, str]:
    """Return (base_amount, currency, period) for a supported unit.

    Raises UnitIncompatible for unsupported units/currencies/periods.
    """
    if amount is None or not unit:
        raise UnitIncompatible("amount/unit missing")
    u = unit.replace(" ", "").strip()
    match = _UNIT_RE.match(u)
    if not match:
        raise UnitIncompatible(f"unsupported unit: {unit!r}")
    core = match.group(1)
    period_raw = match.group(2)
    if period_raw is None:
        period = "total"
    elif period_raw in ("年", "year"):
        period = "year"
    else:
        period = "month"
    core_norm = core.upper() if core.isascii() else core
    if core_norm in ("万美元",):
        raise UnitIncompatible(f"unsupported unit: {unit!r}")
    if core in ("万元", "万"):
        factor, unit_currency = Decimal(10000), "CNY"
    elif core_norm in ("美元", "USD"):
        factor, unit_currency = Decimal(1), "USD"
    elif core in ("人民币元", "人民币", "元") or core_norm in ("CNY", "RMB"):
        factor, unit_currency = Decimal(1), "CNY"
    else:  # pragma: no cover - regex restricts the alternatives
        raise UnitIncompatible(f"unsupported unit: {unit!r}")
    cur_raw = (currency or "").strip()
    if cur_raw:
        cur = CURRENCY_ALIASES.get(cur_raw.upper(), CURRENCY_ALIASES.get(cur_raw))
        if cur is None:
            raise UnitIncompatible(f"unsupported currency: {currency!r}")
        if cur != unit_currency:
            raise UnitIncompatible("currency field disagrees with unit")
    return amount * factor, unit_currency, period


def _valid_claim(amount: Decimal | None) -> bool:
    return amount is not None and amount.is_finite() and amount >= 0


def _derived_values(snippets: list[str], labels: tuple[str, ...]) -> set[tuple[Decimal, str, str]]:
    """Normalized (base, currency, period) values established by snippets.

    A value counts only when an eligible label precedes the number and a
    supported unit immediately follows it, so incidental numbers and
    unit-less numbers never establish a price.
    """
    values: set[tuple[Decimal, str, str]] = set()
    for snippet in snippets:
        for hit in _SNIPPET_AMOUNT_RE.finditer(snippet):
            if not hit.group("unit"):
                continue
            prefix = snippet[:hit.start()]
            if not any(label in prefix for label in labels):
                continue
            try:
                amount = Decimal(hit.group("num").replace(",", ""))
                values.add(normalize_amount(amount, hit.group("unit"), None))
            except UnitIncompatible:
                continue
    return values


def _establish(claims: list[tuple[Decimal | None, str | None, str | None]],
               snippets: list[str], labels: tuple[str, ...]) -> tuple[tuple[Decimal, str, str] | None, str | None]:
    """Check claims against snippet-derived values. Returns (value, reason)."""
    for amount, _unit, _cur in claims:
        if not _valid_claim(amount):
            return None, "invalid_amount"
    derived = _derived_values(snippets, labels)
    if not derived:
        return None, "amount_not_established_from_evidence"
    if len(derived) > 1:
        return None, "conflicting_values_in_evidence"
    value = next(iter(derived))
    for amount, unit, currency in claims:
        try:
            claimed = normalize_amount(amount, unit, currency)
        except UnitIncompatible:
            return None, "unsupported_unit"
        if claimed != value:
            return None, "amount_mismatch_with_evidence"
    return value, None


def _finding(rule: Rule, status: str, reasons: list[str],
             rule_ev: list[dict], bid_ev: list[dict] | None = None,
             details: dict | None = None) -> Finding:
    return Finding(rule_id=rule.id, kind=rule.kind, status=status,
                   mandatory=rule.mandatory, reasons=reasons,
                   rule_evidence=rule_ev, bid_evidence=bid_ev or [],
                   details=details or {})


def _has_status_field(pattern: re.Pattern[str], text: str) -> bool:
    """True when a status field match sits outside quoted tender policy."""
    for match in pattern.finditer(text):
        start = max(text.rfind(mark, 0, match.start()) for mark in "。；\n\r") + 1
        ends = [pos for pos in (text.find(mark, match.end()) for mark in "。；\n\r")
                if pos >= 0]
        segment = text[start:min(ends, default=len(text))]
        if not _POLICY_CONTEXT_RE.search(segment):
            return True
    return False


def _authorization_status_signal(material_key: str | None,
                                 bid_ev: list[dict]) -> str | None:
    """Return the authorization status-field signal in grounded bid evidence."""
    if material_key != "authorization_letter":
        return None
    text = "\n".join(str(evidence.get("snippet", "")) for evidence in bid_ev)
    negative = _has_status_field(_AUTH_NOT_PROVIDED_RE, text)
    positive = _has_status_field(_AUTH_PROVIDED_RE, text)
    if negative and positive:
        return "ambiguous"
    if negative:
        return "negative"
    return "positive" if positive else None


def _fact_for_material(facts: list[Fact], material_key: str | None) -> Fact | None:
    for fact in facts:
        if fact.kind == "material_presence" and fact.material_key == material_key:
            return fact
    return None


def evaluate(rules: list[Rule], facts: list[Fact],
             grounded_rules: dict[str, list[dict]],
             grounded_facts: dict[str, list[dict]],
             conflict_rule_ids: frozenset[str] = frozenset(),
             conflict_fact_ids: frozenset[str] = frozenset()) -> list[Finding]:
    findings: list[Finding] = []
    for rule in sorted(rules, key=lambda r: r.id):
        rule_ev = grounded_rules.get(rule.id, [])
        if rule.id in conflict_rule_ids:
            findings.append(_finding(rule, "unknown",
                                     ["conflicting_rule_definition"], rule_ev))
            continue
        if not rule_ev:
            findings.append(_finding(rule, "unknown",
                                     ["rule_evidence_not_grounded"], rule_ev))
            continue
        if rule.kind == "unsupported_check":
            findings.append(_finding(rule, "out_of_scope",
                                     ["unsupported_check_in_mvp"], rule_ev))
            continue
        if rule.kind == "price_limit":
            findings.append(_eval_price(rule, facts, rule_ev, grounded_facts,
                                        conflict_fact_ids))
        elif rule.kind == "waived_material":
            # Only a deterministic explicit compatible-addendum replacement
            # may waive. A model-generated waived_material (no code-set
            # basis) never clears a rule by itself.
            basis = getattr(rule, "waiver_basis", None) or ""
            if basis.startswith("explicit_addendum_replacement"):
                findings.append(_finding(
                    rule, "not_applicable",
                    ["material_waived_by_explicit_replacement"], rule_ev))
            else:
                findings.append(_finding(
                    rule, "unknown",
                    ["waived_material_requires_explicit_addendum_replacement"],
                    rule_ev))
        elif rule.kind in ("required_material", "conditional_material"):
            findings.append(_eval_material(rule, facts, rule_ev, grounded_facts,
                                           conflict_fact_ids))
        else:  # pragma: no cover - kinds are validated at parse time
            findings.append(_finding(rule, "unknown", ["unknown_rule_kind"], rule_ev))
    return findings


def _eval_price(rule, facts, rule_ev, grounded_facts, conflict_fact_ids) -> Finding:
    price_facts = [f for f in facts if f.kind == "bid_price"]
    if not price_facts:
        return _finding(rule, "unknown", ["missing_bid_price_fact"], rule_ev)
    bid_ev: list[dict] = []
    for fact in price_facts:
        bid_ev.extend(grounded_facts.get(fact.id, []))
    if any(f.id in conflict_fact_ids for f in price_facts):
        return _finding(rule, "unknown", ["conflicting_fact_definition"], rule_ev, bid_ev)
    if not bid_ev:
        return _finding(rule, "unknown", ["fact_evidence_not_grounded"], rule_ev)
    limit, reason = _establish(
        [(rule.amount, rule.unit, rule.currency)],
        [e["snippet"] for e in rule_ev], RULE_PRICE_LABELS)
    if reason is not None:
        return _finding(rule, "unknown", [reason], rule_ev, bid_ev)
    bid, reason = _establish(
        [(f.amount, f.unit, f.currency) for f in price_facts],
        [e["snippet"] for e in bid_ev], FACT_PRICE_LABELS)
    if reason is not None:
        return _finding(rule, "unknown", [reason], rule_ev, bid_ev)
    limit_amt, limit_cur, limit_period = limit
    bid_amt, bid_cur, bid_period = bid
    details = {
        "limit_base_amount": str(limit_amt), "bid_base_amount": str(bid_amt),
        "currency": limit_cur, "period": limit_period,
    }
    if limit_cur != bid_cur or limit_period != bid_period:
        return _finding(rule, "unknown", ["unit_incompatible"], rule_ev, bid_ev, details)
    if bid_amt > limit_amt:
        return _finding(rule, "fail", ["price_exceeds_limit"], rule_ev, bid_ev, details)
    return _finding(rule, "pass", [], rule_ev, bid_ev, details)


def _eval_material(rule, facts, rule_ev, grounded_facts, conflict_fact_ids) -> Finding:
    fact = _fact_for_material(facts, rule.material_key)
    if fact is None:
        return _finding(rule, "unknown", ["missing_material_fact"], rule_ev)
    bid_ev = grounded_facts.get(fact.id, [])
    if fact.id in conflict_fact_ids:
        return _finding(rule, "unknown", ["conflicting_fact_definition"], rule_ev, bid_ev)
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
    signal = _authorization_status_signal(rule.material_key, bid_ev)
    if signal == "ambiguous":
        return _finding(rule, "unknown", ["ambiguous_material_presence"],
                        rule_ev, bid_ev)
    present = fact.present
    if present is True and signal == "negative":
        present = False
    if present is True:
        return _finding(rule, "pass", [], rule_ev, bid_ev)
    if present is False:
        reason = ("missing_required_material" if rule.kind == "required_material"
                  else "missing_conditional_material")
        return _finding(rule, "fail", [reason], rule_ev, bid_ev)
    return _finding(rule, "unknown", ["ambiguous_material_presence"], rule_ev, bid_ev)
