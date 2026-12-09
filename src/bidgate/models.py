"""Typed domain records plus boundary parsing of raw model JSON.

Pure data and parsing only. Parsing raises ValueError with context; the
caller (model boundary) turns that into a partial-failure instead of
trusting malformed extraction.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation

RULE_KINDS = {"price_limit", "required_material", "conditional_material", "unsupported_check"}
FACT_KINDS = {"bid_price", "material_presence"}


@dataclass(frozen=True)
class EvidenceRef:
    role: str  # "rfp" (main + addenda) or "bid"
    page: int  # physical, 1-based PDF page
    snippet: str


@dataclass(frozen=True)
class Rule:
    id: str
    kind: str
    mandatory: bool
    description: str = ""
    amount: Decimal | None = None
    unit: str | None = None
    currency: str | None = None
    material_key: str | None = None
    exception_key: str | None = None
    condition_key: str | None = None
    evidence: tuple[EvidenceRef, ...] = ()


@dataclass(frozen=True)
class Fact:
    id: str
    kind: str
    amount: Decimal | None = None
    unit: str | None = None
    currency: str | None = None
    material_key: str | None = None
    present: bool | None = None
    exception_applies: bool | None = None
    condition_met: bool | None = None
    evidence: tuple[EvidenceRef, ...] = ()


@dataclass
class Finding:
    rule_id: str
    kind: str
    status: str  # pass | fail | unknown | out_of_scope | not_applicable
    mandatory: bool
    reasons: list[str]
    rule_evidence: list[dict] = field(default_factory=list)
    bid_evidence: list[dict] = field(default_factory=list)
    details: dict = field(default_factory=dict)

    def to_dict(self) -> dict:
        return {
            "rule_id": self.rule_id,
            "kind": self.kind,
            "status": self.status,
            "mandatory": self.mandatory,
            "reasons": self.reasons,
            "rule_evidence": self.rule_evidence,
            "bid_evidence": self.bid_evidence,
            "details": self.details,
        }


def _decimal(value, ctx: str) -> Decimal | None:
    if value is None:
        return None
    if isinstance(value, bool):
        raise ValueError(f"{ctx}: amount must not be boolean")
    try:
        return Decimal(str(value))
    except InvalidOperation as exc:
        raise ValueError(f"{ctx}: amount is not a number: {value!r}") from exc


def _opt_str(value, ctx: str) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValueError(f"{ctx}: expected string, got {type(value).__name__}")
    return value or None


def _opt_bool(value, ctx: str) -> bool | None:
    if value is None:
        return None
    if not isinstance(value, bool):
        raise ValueError(f"{ctx}: expected true/false/null")
    return value


def parse_evidence(raw, ctx: str) -> tuple[EvidenceRef, ...]:
    if raw is None:
        return ()
    if not isinstance(raw, list):
        raise ValueError(f"{ctx}: evidence must be a list")
    out = []
    for i, item in enumerate(raw):
        ictx = f"{ctx}.evidence[{i}]"
        if not isinstance(item, dict):
            raise ValueError(f"{ictx}: evidence must be an object")
        role = item.get("role")
        if role not in ("rfp", "bid"):
            raise ValueError(f"{ictx}: role must be 'rfp' or 'bid'")
        page = item.get("page")
        if not isinstance(page, int) or isinstance(page, bool) or page < 1:
            raise ValueError(f"{ictx}: page must be a positive integer")
        snippet = item.get("snippet")
        if not isinstance(snippet, str) or not snippet.strip():
            raise ValueError(f"{ictx}: snippet must be a non-empty string")
        out.append(EvidenceRef(role=role, page=page, snippet=snippet))
    return tuple(out)


def parse_rule(raw, ctx: str = "rule") -> Rule:
    if not isinstance(raw, dict):
        raise ValueError(f"{ctx}: must be an object")
    rid = raw.get("id")
    if not isinstance(rid, str) or not rid.strip():
        raise ValueError(f"{ctx}: id must be a non-empty string")
    kind = raw.get("kind")
    if kind not in RULE_KINDS:
        raise ValueError(f"{ctx} ({rid}): unknown kind {kind!r}")
    mandatory = raw.get("mandatory")
    if not isinstance(mandatory, bool):
        raise ValueError(f"{ctx} ({rid}): mandatory must be true/false")
    return Rule(
        id=rid,
        kind=kind,
        mandatory=mandatory,
        description=_opt_str(raw.get("description"), ctx) or "",
        amount=_decimal(raw.get("amount"), ctx),
        unit=_opt_str(raw.get("unit"), ctx),
        currency=_opt_str(raw.get("currency"), ctx),
        material_key=_opt_str(raw.get("material_key"), ctx),
        exception_key=_opt_str(raw.get("exception_key"), ctx),
        condition_key=_opt_str(raw.get("condition_key"), ctx),
        evidence=parse_evidence(raw.get("evidence"), f"{ctx} ({rid})"),
    )


def parse_fact(raw, ctx: str = "fact") -> Fact:
    if not isinstance(raw, dict):
        raise ValueError(f"{ctx}: must be an object")
    fid = raw.get("id")
    if not isinstance(fid, str) or not fid.strip():
        raise ValueError(f"{ctx}: id must be a non-empty string")
    kind = raw.get("kind")
    if kind not in FACT_KINDS:
        raise ValueError(f"{ctx} ({fid}): unknown kind {kind!r}")
    return Fact(
        id=fid,
        kind=kind,
        amount=_decimal(raw.get("amount"), ctx),
        unit=_opt_str(raw.get("unit"), ctx),
        currency=_opt_str(raw.get("currency"), ctx),
        material_key=_opt_str(raw.get("material_key"), ctx),
        present=_opt_bool(raw.get("present"), ctx),
        exception_applies=_opt_bool(raw.get("exception_applies"), ctx),
        condition_met=_opt_bool(raw.get("condition_met"), ctx),
        evidence=parse_evidence(raw.get("evidence"), f"{ctx} ({fid})"),
    )


def parse_extraction(raw) -> tuple[list[Rule], list[Fact]]:
    if not isinstance(raw, dict):
        raise ValueError("extraction must be an object with rules/facts")
    rules_raw = raw.get("rules", [])
    facts_raw = raw.get("facts", [])
    if not isinstance(rules_raw, list) or not isinstance(facts_raw, list):
        raise ValueError("rules and facts must be lists")
    rules = [parse_rule(r, f"rules[{i}]") for i, r in enumerate(rules_raw)]
    facts = [parse_fact(f, f"facts[{i}]") for i, f in enumerate(facts_raw)]
    return rules, facts
