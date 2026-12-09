"""Typed domain records plus boundary parsing of raw model JSON.

Pure data and parsing only. Parsing raises ValueError with context; the
caller (model boundary) turns that into a partial-failure instead of
trusting malformed extraction.
"""
from __future__ import annotations

import math
import re
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal, InvalidOperation

RULE_KINDS = {
    "price_limit", "required_material", "conditional_material",
    "waived_material", "unsupported_check",
}
FACT_KINDS = {"bid_price", "material_presence"}

_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_ISO_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")

IMAGE_CANDIDATE_FIELDS = (
    "document_type", "entity_name", "expiry_date", "lot",
)

# Canonical keys shared by every extraction prompt (live and harness).
# The deterministic backstop emits these exact keys; a session model
# that invents synonyms cannot merge with it and the finding stays
# unknown. Other materials still need one stable snake_case key used
# identically in the rule and the matching fact.
CANONICAL_KEY_GUIDANCE = (
    "Use these canonical keys where they apply: "
    "material_key authorization_letter for an authorization letter "
    "(授权书； prefer rule id authorization_required), "
    "qualification_certificate for a qualification certificate "
    "(资质证书； prefer rule id qualification_certificate_required), "
    "subcontractor_qualification for subcontractor qualification proof "
    "(分包主体资质证明； prefer rule id subcontract_evidence); "
    "exception_key legal_representative_participation for the "
    "legal-representative-participation exception; "
    "condition_key bid_declares_subcontracting when the requirement "
    "applies only if the bidder subcontracts. "
    "currency must be an ISO code such as CNY or USD, not a currency name."
)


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
    # Set only by deterministic code for an explicit compatible addendum
    # replacement. Model output can never set this (parse_rule ignores any
    # supplied value); checks.py refuses to clear a waived_material rule
    # whose basis is missing.
    waiver_basis: str | None = None


@dataclass(frozen=True)
class NormalizedBBox:
    """Bounded page-relative box: 0 <= x0 < x1 <= 1, same for y."""

    x0: float
    y0: float
    x1: float
    y1: float

    def __post_init__(self) -> None:
        for name in ("x0", "y0", "x1", "y1"):
            value = getattr(self, name)
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                raise ValueError(f"bbox.{name} must be a number")
            if not math.isfinite(float(value)) or not 0.0 <= float(value) <= 1.0:
                raise ValueError(f"bbox.{name} must be within [0, 1]")
        if not float(self.x0) < float(self.x1) or not float(self.y0) < float(self.y1):
            raise ValueError("bbox must have x0 < x1 and y0 < y1")
        if float(self.x1) - float(self.x0) < 0.01 or float(self.y1) - float(self.y0) < 0.01:
            raise ValueError("bbox is too small to reproduce a bounded crop")

    def to_dict(self) -> dict:
        return {
            "x0": float(self.x0), "y0": float(self.y0),
            "x1": float(self.x1), "y1": float(self.y1),
        }


def parse_bbox(raw, ctx: str = "bbox") -> NormalizedBBox:
    if isinstance(raw, NormalizedBBox):
        return raw
    if isinstance(raw, dict):
        keys = set(raw)
        if keys != {"x0", "y0", "x1", "y1"}:
            raise ValueError(f"{ctx}: bbox must have exactly x0, y0, x1, y1")
        values = [raw["x0"], raw["y0"], raw["x1"], raw["y1"]]
    elif isinstance(raw, (list, tuple)):
        if len(raw) != 4:
            raise ValueError(f"{ctx}: bbox list must have 4 numbers")
        values = list(raw)
    else:
        raise ValueError(f"{ctx}: bbox must be an object or 4-number list")
    try:
        return NormalizedBBox(*(float(v) for v in values))
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{ctx}: invalid bbox: {exc}") from exc


def parse_iso_date(value, ctx: str) -> str:
    if not isinstance(value, str) or not _ISO_DATE_RE.match(value.strip()):
        raise ValueError(f"{ctx}: date must be YYYY-MM-DD")
    text = value.strip()
    try:
        date.fromisoformat(text)
    except ValueError as exc:
        raise ValueError(f"{ctx}: not a real calendar date: {text!r}") from exc
    return text


@dataclass(frozen=True)
class ImageCandidate:
    """One live-adapter image candidate. Apparent fields only.

    A candidate is never, by itself, established fact. Seal/signature
    fields record appearance only; validity is never determined here.
    """

    id: str
    material_key: str
    page: int
    bbox: NormalizedBBox
    role: str = "bid"
    source_label: str = ""
    source_file: str = ""
    source_sha256: str = ""
    document_type: str | None = None
    entity_name: str | None = None
    expiry_date: str | None = None
    lot: str | None = None
    readable: bool | None = None
    apparent_seal_present: bool | None = None
    apparent_signature_present: bool | None = None

    def field_value(self, field_name: str) -> str | None:
        if field_name not in IMAGE_CANDIDATE_FIELDS:
            raise ValueError(f"unknown image candidate field {field_name!r}")
        value = getattr(self, field_name)
        return value if isinstance(value, str) and value else None

    def source_dict(self) -> dict:
        return {
            "role": self.role,
            "label": self.source_label,
            "file": self.source_file,
            "sha256": self.source_sha256,
            "page": self.page,
            "bbox": self.bbox.to_dict(),
        }


@dataclass(frozen=True)
class ImageFieldConfirmation:
    """Human confirmation bound to one source hash, region and field."""

    source_sha256: str
    source_label: str
    page: int
    bbox: NormalizedBBox
    field: str
    value: str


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


_CANDIDATE_KEYS = {
    "id", "material_key", "role", "page", "bbox",
    "source_label", "source_file", "source_sha256", "apparent_fields",
}
_APPARENT_KEYS = {
    "document_type", "entity_name", "expiry_date", "lot", "readable",
    "apparent_seal_present", "apparent_signature_present",
}


def _candidate_str(value, ctx: str) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValueError(f"{ctx}: must be a string or null")
    return value.strip() or None


def _candidate_bool(value, ctx: str) -> bool | None:
    if value is None:
        return None
    if not isinstance(value, bool):
        raise ValueError(f"{ctx}: must be true/false/null")
    return value


def parse_image_candidate(raw, ctx: str = "image_candidate", doc=None) -> ImageCandidate:
    """Strict boundary parse of one raw image candidate.

    Raises ValueError on structural problems (bad bbox/page/hash, unsafe
    or unknown keys). Callers that must keep one bad candidate from
    discarding the batch catch ValueError per candidate and record a
    diagnostic instead (see risks.parse_image_candidates).
    """
    if not isinstance(raw, dict):
        raise ValueError(f"{ctx}: must be an object")
    unknown = set(raw) - _CANDIDATE_KEYS
    if unknown:
        raise ValueError(f"{ctx}: unknown fields {sorted(unknown)!r}")
    cid = raw.get("id")
    if not isinstance(cid, str) or not cid.strip():
        raise ValueError(f"{ctx}: id must be a non-empty string")
    material_key = raw.get("material_key")
    if not isinstance(material_key, str) or not material_key.strip():
        raise ValueError(f"{ctx} ({cid}): material_key must be a non-empty string")
    page = raw.get("page")
    if not isinstance(page, int) or isinstance(page, bool) or page < 1:
        raise ValueError(f"{ctx} ({cid}): page must be a positive integer")
    bbox = parse_bbox(raw.get("bbox"), f"{ctx} ({cid}).bbox")
    fields = raw.get("apparent_fields") or {}
    if not isinstance(fields, dict):
        raise ValueError(f"{ctx} ({cid}): apparent_fields must be an object")
    unknown_fields = set(fields) - _APPARENT_KEYS
    if unknown_fields:
        raise ValueError(
            f"{ctx} ({cid}): unknown apparent fields {sorted(unknown_fields)!r}")
    expiry = fields.get("expiry_date")
    if expiry is not None:
        expiry = parse_iso_date(expiry, f"{ctx} ({cid}).expiry_date")
    role = raw.get("role") or (doc.role if doc is not None else "bid")
    if role not in ("rfp", "bid"):
        raise ValueError(f"{ctx} ({cid}): role must be 'rfp' or 'bid'")
    source_label = raw.get("source_label") or ""
    source_file = raw.get("source_file") or ""
    source_sha256 = raw.get("source_sha256") or ""
    if doc is not None:
        if role != doc.role:
            raise ValueError(f"{ctx} ({cid}): role does not match source document")
        if page > len(doc.pages):
            raise ValueError(f"{ctx} ({cid}): page is outside the source document")
        actual_sha = getattr(doc, "sha256", "") or ""
        if not actual_sha:
            raise ValueError(f"{ctx} ({cid}): source document hash unavailable")
        if source_sha256 and source_sha256 != actual_sha:
            raise ValueError(f"{ctx} ({cid}): source_sha256 does not match document")
        if source_label and source_label != doc.label:
            raise ValueError(f"{ctx} ({cid}): source_label does not match document")
        if source_file and source_file != doc.file_name:
            raise ValueError(f"{ctx} ({cid}): source_file does not match document")
        source_label, source_file, source_sha256 = doc.label, doc.file_name, actual_sha
    elif source_sha256 and not _SHA256_RE.match(str(source_sha256)):
        raise ValueError(f"{ctx} ({cid}): source_sha256 must be 64 hex chars")
    return ImageCandidate(
        id=cid.strip(),
        material_key=material_key.strip(),
        page=page,
        bbox=bbox,
        role=role,
        source_label=str(source_label),
        source_file=str(source_file),
        source_sha256=str(source_sha256),
        document_type=_candidate_str(
            fields.get("document_type"), f"{ctx} ({cid}).document_type"),
        entity_name=_candidate_str(
            fields.get("entity_name"), f"{ctx} ({cid}).entity_name"),
        expiry_date=expiry,
        lot=_candidate_str(fields.get("lot"), f"{ctx} ({cid}).lot"),
        readable=_candidate_bool(fields.get("readable"), f"{ctx} ({cid}).readable"),
        apparent_seal_present=_candidate_bool(
            fields.get("apparent_seal_present"),
            f"{ctx} ({cid}).apparent_seal_present"),
        apparent_signature_present=_candidate_bool(
            fields.get("apparent_signature_present"),
            f"{ctx} ({cid}).apparent_signature_present"),
    )


def parse_image_field_confirmation(raw, ctx: str = "confirmation") -> ImageFieldConfirmation:
    if not isinstance(raw, dict):
        raise ValueError(f"{ctx}: must be an object")
    allowed = {"source_sha256", "source_label", "page", "bbox", "field", "value"}
    unknown = set(raw) - allowed
    if unknown:
        raise ValueError(f"{ctx}: unknown fields {sorted(unknown)!r}")
    sha = raw.get("source_sha256")
    if not isinstance(sha, str) or not _SHA256_RE.match(sha):
        raise ValueError(f"{ctx}: source_sha256 must be 64 hex chars")
    label = raw.get("source_label")
    if not isinstance(label, str) or not label.strip():
        raise ValueError(f"{ctx}: source_label must be a non-empty string")
    page = raw.get("page")
    if not isinstance(page, int) or isinstance(page, bool) or page < 1:
        raise ValueError(f"{ctx}: page must be a positive integer")
    field_name = raw.get("field")
    if field_name not in IMAGE_CANDIDATE_FIELDS:
        raise ValueError(f"{ctx}: field must be one of {IMAGE_CANDIDATE_FIELDS!r}")
    value = raw.get("value")
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{ctx}: value must be a non-empty string")
    return ImageFieldConfirmation(
        source_sha256=sha, source_label=label.strip(), page=page,
        bbox=parse_bbox(raw.get("bbox"), f"{ctx}.bbox"),
        field=field_name, value=value.strip(),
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
