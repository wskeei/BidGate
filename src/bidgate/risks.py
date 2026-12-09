"""P0 high-risk deterministic backstop, addendum supersession and image
candidates (roadmap PR3). Pure functions over typed docs/rules; engine/cli
integration happens later through the entry points documented at the end
of this module. Nothing here calls a provider, writes files, or promotes
a model/image claim without grounded source text or a bound confirmation.

Supported patterns are deliberately narrow. Anything outside them yields
a diagnostic with status unknown, never a guessed rule.
"""
from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass, field, replace
from datetime import date

from .grounding import doc_sha256, ground, verify_candidate_source
from .models import (
    IMAGE_CANDIDATE_FIELDS,
    EvidenceRef,
    Fact,
    ImageCandidate,
    ImageFieldConfirmation,
    Rule,
    parse_image_candidate,
    parse_iso_date,
)
from .pdfdoc import PdfDoc, normalize_text, render_page_crop_png

# --------------------------------------------------------------------------
# Diagnostics and source references
# --------------------------------------------------------------------------


@dataclass(frozen=True)
class RiskDiagnostic:
    code: str
    message: str
    action: str
    sources: tuple[dict, ...] = ()

    def to_dict(self) -> dict:
        return {
            "code": self.code, "message": self.message,
            "action": self.action, "sources": list(self.sources),
        }


def _source_ref(doc: PdfDoc, page: int, snippet: str) -> dict:
    return {
        "role": doc.role, "label": doc.label, "file": doc.file_name,
        "sha256": doc_sha256(doc), "page": page, "snippet": snippet,
    }


def _diag(code: str, message: str, action: str, sources=()) -> RiskDiagnostic:
    return RiskDiagnostic(code=code, message=message, action=action,
                          sources=tuple(sources))


# --------------------------------------------------------------------------
# (1) Deterministic high-risk recall backstop
# --------------------------------------------------------------------------


@dataclass(frozen=True)
class _MaterialSpec:
    material_key: str
    terms: tuple[str, ...]
    rule_id: str
    default_kind: str


MATERIAL_SPECS = (
    _MaterialSpec(
        material_key="authorization_letter",
        terms=("授权委托书", "授权书", "authorization letter"),
        rule_id="authorization_required", default_kind="required_material"),
    _MaterialSpec(
        material_key="qualification_certificate",
        terms=("资质证书", "资格证书"),
        rule_id="qualification_certificate_required",
        default_kind="required_material"),
    _MaterialSpec(
        material_key="subcontractor_qualification",
        terms=("分包承担主体的资质等级证明", "分包主体资质证明",
               "分包承担主体资质证书"),
        rule_id="subcontract_evidence", default_kind="conditional_material"),
)

_LEGAL_REP_EXCEPTION = "legal_representative_participation"
_SUBCONTRACT_CONDITION = "bid_declares_subcontracting"
_REQUIRED_VERBS = "(?:必须|须|应当|应)"
_CONDITION_HINTS = ("若", "如", "除非", "情形下", "情况下")


@dataclass(frozen=True)
class _Segment:
    page: int
    text: str

    @property
    def compact(self) -> str:
        return normalize_text(self.text)


@dataclass(frozen=True)
class _Clause:
    fragments: tuple[_Segment, ...]

    @property
    def compact(self) -> str:
        return "".join(s.compact for s in self.fragments)

    @property
    def covered(self) -> set[tuple[int, str]]:
        return {(s.page, s.compact) for s in self.fragments}


def _segments(doc: PdfDoc) -> dict[int, list[_Segment]]:
    by_page: dict[int, list[_Segment]] = {}
    for info in doc.pages:
        segs = []
        for hit in re.finditer(r"[^。；！？\n]+[。；！？\n]?", info.text):
            text = hit.group(0).strip()
            if text:
                segs.append(_Segment(page=info.page, text=text))
        by_page[info.page] = segs
    return by_page


def _has_term(compact: str, spec: _MaterialSpec) -> bool:
    return any(normalize_text(t) in compact for t in spec.terms)


def _is_required(compact: str, spec: _MaterialSpec) -> bool:
    for term in spec.terms:
        t = normalize_text(term)
        patterns = (
            rf"{_REQUIRED_VERBS}(?:包含|提供|附|提交)[^，。；]*?{t}",
            rf"{t}[^，。；]{{0,20}}?{_REQUIRED_VERBS}[^，。；]*?(?:提供|包含|附|提交)",
        )
        if any(re.search(p, compact) for p in patterns):
            return True
    return bool(re.search(
        r"(must|shall)\s+(include|provide|submit)[^.;]*authorization letter",
        compact, re.IGNORECASE))


def _waiver_match(compact: str, spec: _MaterialSpec):
    for term in spec.terms:
        hit = re.search(
            rf"(?:无需|无须|不需|免于)(?:提供)?{normalize_text(term)}", compact)
        if hit:
            return hit
    return None


def _is_alternative(compact: str, spec: _MaterialSpec) -> bool:
    """Required clause joining this material to an alternative with 或."""
    if not _has_term(compact, spec):
        return False
    for term in spec.terms:
        t = normalize_text(term)
        if re.search(rf"{t}[^，。；]*?或[^，。；]*?(?:证明|证书|身份|法定代表人)", compact):
            return True
    return False


def _classify(clause: _Clause, spec: _MaterialSpec) -> set[str]:
    compact = clause.compact
    flags: set[str] = set()
    if not _has_term(compact, spec):
        return flags
    waiver = _waiver_match(compact, spec)
    if waiver is not None:
        before = compact[:waiver.start()]
        if re.search(r"法定代表人[^，。；]*?(?:参加|亲自|本人|出席)", before):
            flags.add("conditional_waiver_legal_rep")
        elif any(h in before for h in _CONDITION_HINTS) \
                or re.search(r"(?:时|下)[^，。；]*$", before):
            flags.add("conditional_waiver_other")
        else:
            flags.add("unconditional_waiver")
        return flags
    if _is_alternative(compact, spec) and _is_required(compact, spec):
        flags.add("ambiguous_alternative")
        return flags
    if _is_required(compact, spec):
        if spec.material_key == "subcontractor_qualification":
            if "拟分包" in compact:
                flags.add("conditional_required")
            else:
                flags.add("required_no_condition")
        else:
            flags.add("required")
    return flags


def _adjacent_within_page_clauses(by_page: dict[int, list[_Segment]]) -> list[_Clause]:
    """Join an unterminated condition tail to the next segment on its page.

    The same split the cross-page join handles also occurs inside one
    page when extracted lines break a clause: "条件条款（分包）：投标人
    拟分包的，" followed by "须提供分包承担主体的资质等级证明；". Without
    this join the required segment alone reads as an unconditional
    requirement and the agreed model+backstop rule stays conflicted.
    """
    clauses: list[_Clause] = []
    for segs in by_page.values():
        for index, left in enumerate(segs[:-1]):
            if re.search(r"投标人拟分包的[，,]?$", left.compact) or (
                    "拟分包的" in left.compact
                    and not left.compact.endswith(("。", "；"))):
                for seg in segs[index + 1:index + 5]:
                    if any(_has_term(seg.compact, s) and _is_required(seg.compact, s)
                           for s in MATERIAL_SPECS):
                        clauses.append(_Clause(fragments=(left, seg)))
                        break
    return clauses


def _cross_page_clauses(doc: PdfDoc,
                        by_page: dict[int, list[_Segment]]) -> list[_Clause]:
    clauses: list[_Clause] = []
    pages = [p.page for p in doc.pages]
    for left_page, right_page in zip(pages, pages[1:]):
        if right_page != left_page + 1:
            continue
        left_segs = by_page.get(left_page, [])
        right_segs = by_page.get(right_page, [])
        if not left_segs or not right_segs:
            continue
        left = left_segs[-1]
        # Conditional subcontract split over the page break: condition tail
        # at the end of page N, required material early on page N+1 (a page
        # header/title may sit between them in extracted text).
        if re.search(r"投标人拟分包的[，,]?$", left.compact) or (
                "拟分包的" in left.compact
                and not left.compact.endswith(("。", "；"))):
            for seg in right_segs[:4]:
                if any(_has_term(seg.compact, s) and _is_required(seg.compact, s)
                       for s in MATERIAL_SPECS):
                    clauses.append(_Clause(fragments=(left, seg)))
                    break
        # Alternative-material conjunction completed on the next page
        # ("…授权书或法定代表人身份证明，" / "二者任一均可。").
        if "或" in left.compact and not left.compact.endswith(("。", "；")):
            for seg in right_segs[:4]:
                if re.search(r"(?:任一|任选其一|均可)", seg.compact):
                    clauses.append(_Clause(fragments=(left, seg)))
                    break
    return clauses


@dataclass(frozen=True)
class BackstopExtraction:
    rules: tuple[Rule, ...] = ()
    diagnostics: tuple[RiskDiagnostic, ...] = ()
    conflict_rule_ids: frozenset[str] = frozenset()

    def to_dict(self) -> dict:
        return {
            "rules": [
                {"id": r.id, "kind": r.kind, "mandatory": r.mandatory,
                 "material_key": r.material_key,
                 "exception_key": r.exception_key,
                 "condition_key": r.condition_key,
                 "evidence": [
                     {"role": e.role, "page": e.page, "snippet": e.snippet}
                     for e in r.evidence]}
                for r in self.rules],
            "diagnostics": [d.to_dict() for d in self.diagnostics],
            "conflict_rule_ids": sorted(self.conflict_rule_ids),
        }


def _evidence_refs(doc: PdfDoc, clauses) -> tuple[EvidenceRef, ...]:
    refs = []
    seen = set()
    for clause in clauses:
        for seg in clause.fragments:
            key = (seg.page, seg.text)
            if key not in seen:
                seen.add(key)
                refs.append(EvidenceRef(role=doc.role, page=seg.page,
                                        snippet=seg.text))
    return tuple(refs)


def _clause_sources(doc: PdfDoc, clauses) -> list[dict]:
    out = []
    seen = set()
    for clause in clauses:
        for seg in clause.fragments:
            key = (seg.page, seg.text)
            if key not in seen:
                seen.add(key)
                out.append(_source_ref(doc, seg.page, seg.text))
    return out


def scan_high_risk_backstop(doc: PdfDoc) -> BackstopExtraction:
    """Deterministic narrow-pattern recall over one RFP-role document.

    Independent of any model rule: it reads only extracted page text.
    Ambiguity (alternative materials, unsupported waiver conditions) and
    contradictions (required vs unconditional waiver) produce diagnostics
    and conflict ids that keep the finding unknown instead of pass/fail.
    """
    if doc.role != "rfp":
        return BackstopExtraction(diagnostics=(
            _diag("backstop_unsupported_role",
                  "high-risk backstop scans tender-side documents only",
                  "run the backstop on the RFP or an addendum document"),))
    by_page = _segments(doc)
    within = [_Clause(fragments=(s,)) for segs in by_page.values() for s in segs]
    cross = _cross_page_clauses(doc, by_page)
    clauses = within + cross + _adjacent_within_page_clauses(by_page)
    rules: list[Rule] = []
    diagnostics: list[RiskDiagnostic] = []
    conflicts: set[str] = set()

    for spec in MATERIAL_SPECS:
        classified: dict[str, list[_Clause]] = {}
        for clause in clauses:
            for flag in _classify(clause, spec):
                classified.setdefault(flag, []).append(clause)
        # A cross-page clause subsumes the single-page fragments it joined,
        # so the plain fragment alone must not read as "no condition".
        if "conditional_required" in classified:
            covered = set()
            for c in classified["conditional_required"]:
                covered |= c.covered
            classified["required_no_condition"] = [
                c for c in classified.get("required_no_condition", [])
                if not c.covered <= covered]
        if "ambiguous_alternative" in classified:
            expect = classified["ambiguous_alternative"]
            covered = set()
            for c in expect:
                covered |= c.covered
            classified["ambiguous_alternative"] = [
                c for c in expect if len(c.fragments) > 1] or expect[:1]
            diagnostics.append(_diag(
                "ambiguous_alternative_material",
                f"required clause for {spec.material_key} joins an alternative "
                "with 或; applicability is not established by the supported "
                "patterns",
                "confirm which alternative satisfies the clause, then re-run; "
                "do not treat the clause as specifying this material alone",
                _clause_sources(doc, classified["ambiguous_alternative"])))
            continue
        required = classified.get("required", [])
        waiver = classified.get("unconditional_waiver", [])
        legal = classified.get("conditional_waiver_legal_rep", [])
        cond_waiver = classified.get("conditional_waiver_other", [])
        if cond_waiver:
            if required:
                conflicts.add(spec.rule_id)
            diagnostics.append(_diag(
                "ambiguous_waiver_condition",
                f"waiver for {spec.material_key} carries a condition outside "
                "the supported legal-representative exception pattern",
                "confirm whether the waiver condition applies, then re-run",
                _clause_sources(doc, cond_waiver)))
        if spec.material_key == "subcontractor_qualification":
            cond_req = classified.get("conditional_required", [])
            plain = classified.get("required_no_condition", [])
            if cond_req:
                rules.append(Rule(
                    id=spec.rule_id, kind="conditional_material", mandatory=True,
                    description="支持模式跨页/正文分包资质条款（本地确定性回溯）",
                    material_key=spec.material_key,
                    condition_key=_SUBCONTRACT_CONDITION,
                    evidence=_evidence_refs(doc, cond_req)))
                continue
            if plain:
                conflicts.add(spec.rule_id)
                diagnostics.append(_diag(
                    "ambiguous_subcontract_condition",
                    "subcontractor qualification is required without a "
                    "supported 拟分包的 condition in the supplied text",
                    "confirm whether the material is unconditional or only "
                    "required when subcontracting, then re-run",
                    _clause_sources(doc, plain)))
                rules.append(Rule(
                    id=spec.rule_id, kind="conditional_material", mandatory=True,
                    description="分包资质条款（条件不明确，本地确定性回溯）",
                    material_key=spec.material_key,
                    condition_key=_SUBCONTRACT_CONDITION,
                    evidence=_evidence_refs(doc, plain)))
            continue
        if required and waiver:
            conflicts.add(spec.rule_id)
            diagnostics.append(_diag(
                "contradictory_high_risk_clauses",
                f"{spec.material_key} is both required and unconditionally "
                "waived in the same supplied document; neither clause is "
                "hidden",
                "resolve the contradiction from the tender source (or an "
                "explicit applicable addendum), then re-run",
                _clause_sources(doc, required + waiver)))
            rules.append(Rule(
                id=spec.rule_id, kind=spec.default_kind, mandatory=True,
                description="材料条款互相矛盾（本地确定性回溯）",
                material_key=spec.material_key,
                evidence=_evidence_refs(doc, required + waiver)))
            continue
        if required:
            exception_key = None
            if legal:
                exception_key = _LEGAL_REP_EXCEPTION \
                    if spec.material_key == "authorization_letter" else None
                if exception_key is None:
                    conflicts.add(spec.rule_id)
                    diagnostics.append(_diag(
                        "ambiguous_waiver_condition",
                        f"conditional waiver for {spec.material_key} is not "
                        "the supported legal-representative exception",
                        "confirm the waiver condition scope, then re-run",
                        _clause_sources(doc, legal)))
            rules.append(Rule(
                id=spec.rule_id, kind=spec.default_kind, mandatory=True,
                description="支持模式强制材料条款（本地确定性回溯）",
                material_key=spec.material_key, exception_key=exception_key,
                evidence=_evidence_refs(doc, required + legal)))
    return BackstopExtraction(rules=tuple(rules),
                              diagnostics=tuple(diagnostics),
                              conflict_rule_ids=frozenset(conflicts))


@dataclass(frozen=True)
class BackstopMerge:
    rules: tuple[Rule, ...] = ()
    conflict_rule_ids: frozenset[str] = frozenset()
    diagnostics: tuple[RiskDiagnostic, ...] = ()
    instances: tuple[tuple[Rule, PdfDoc], ...] = ()

    def to_dict(self) -> dict:
        return {
            "conflict_rule_ids": sorted(self.conflict_rule_ids),
            "diagnostics": [d.to_dict() for d in self.diagnostics],
            "rules": [r.id for r in self.rules],
        }


def _amount_key(rule: Rule) -> str:
    if rule.amount is None:
        return ""
    try:
        return str(rule.amount.normalize())
    except Exception:
        return str(rule.amount)


def _semantic_key(rule: Rule) -> tuple:
    # Evidence and description are deliberately excluded: the same rule
    # quoted on two pages/documents is one definition with two quotes.
    return (rule.kind, rule.mandatory, rule.material_key, rule.exception_key,
            rule.condition_key, _amount_key(rule), rule.unit, rule.currency,
            bool(getattr(rule, "waiver_basis", None)))


def semantic_split_conflicts(instances):
    """Group rule instances by id using semantic identity only.

    Returns (unique_rules, conflict_rule_ids). Unlike dataclass-equality
    splitting, differing evidence snippets or descriptions for the same
    semantic definition do not conflict; every instance stays available
    in the caller's instance list so grounding retains all valid quotes.
    Contradictory semantic definitions keep the first rule, mark the id
    conflicted, and grounding the full instance list preserves both
    citations for the unknown finding.
    """
    unique: dict[str, Rule] = {}
    semantics: dict[str, set] = {}
    for rule, _doc in instances:
        unique.setdefault(rule.id, rule)
        semantics.setdefault(rule.id, set()).add(_semantic_key(rule))
    conflicts = frozenset(rid for rid, keys in semantics.items() if len(keys) > 1)
    return tuple(unique.values()), conflicts



def incorporate_backstop(model_instances, docs: list[PdfDoc]) -> BackstopMerge:
    """Scan each supplied RFP doc and merge with model rule instances.

    Matching is by material key for material kinds. Semantically equal
    rules merge evidence (both instances stay in `instances` for
    grounding); semantically different rules for the same material yield
    a conflict id, so the finding stays unknown with both citations.
    """
    instances: list[tuple[Rule, PdfDoc]] = list(model_instances)
    unique: dict[str, Rule] = {}
    for rule, _doc in model_instances:
        unique.setdefault(rule.id, rule)
    conflicts: set[str] = set()
    diagnostics: list[RiskDiagnostic] = []
    for doc in docs:
        extraction = scan_high_risk_backstop(doc)
        diagnostics.extend(extraction.diagnostics)
        conflicts |= set(extraction.conflict_rule_ids)
        for backstop_rule in extraction.rules:
            matched_id = None
            matched_rule = None
            if backstop_rule.material_key:
                for rule_id, rule in unique.items():
                    if rule.material_key == backstop_rule.material_key and rule.kind in (
                            "required_material", "conditional_material",
                            "waived_material"):
                        matched_id, matched_rule = rule_id, rule
                        break
            if matched_rule is None:
                unique[backstop_rule.id] = backstop_rule
                instances.append((backstop_rule, doc))
                continue
            clone = replace(backstop_rule, id=matched_id)
            instances.append((clone, doc))
            if _semantic_key(matched_rule) != _semantic_key(backstop_rule):
                conflicts.add(matched_id)
                diagnostics.append(_diag(
                    "backstop_model_rule_conflict",
                    f"backstop rule for {backstop_rule.material_key} disagrees "
                    "with the model rule on kind/mandatory/exception/condition; "
                    "both citations are preserved and the finding stays unknown",
                    "review the cited pages on both sides, then re-run",
                    _clause_sources(doc, [_Clause(fragments=tuple(
                        _Segment(page=e.page, text=e.snippet)
                        for e in backstop_rule.evidence))])
                    + [_source_ref(d, e.page, e.snippet)
                       for e in matched_rule.evidence
                       for _r, d in model_instances if _r.id == matched_id]))
    return BackstopMerge(rules=tuple(unique.values()),
                         conflict_rule_ids=frozenset(conflicts),
                         diagnostics=tuple(diagnostics),
                         instances=tuple(instances))


# --------------------------------------------------------------------------
# (2) Explicit addendum supersession with scope proof
# --------------------------------------------------------------------------


@dataclass(frozen=True)
class ScopeTokens:
    project_name: str | None = None
    project_code: str | None = None
    lot: str | None = None
    evidence: tuple[dict, ...] = ()
    conflicting_fields: tuple[str, ...] = ()


@dataclass(frozen=True)
class ScopeAssessment:
    status: str  # compatible | incompatible | unknown
    shared_fields: tuple[str, ...] = ()
    conflicting_fields: tuple[str, ...] = ()
    main_tokens: ScopeTokens = field(default_factory=ScopeTokens)
    addendum_tokens: ScopeTokens = field(default_factory=ScopeTokens)
    sources: tuple[dict, ...] = ()

    def to_dict(self) -> dict:
        return {
            "status": self.status,
            "shared_fields": list(self.shared_fields),
            "conflicting_fields": list(self.conflicting_fields),
            "sources": list(self.sources),
        }


def _norm_token(value: str) -> str:
    return normalize_text(value).strip("（）：:，。；|")


def extract_scope_tokens(doc: PdfDoc) -> ScopeTokens:
    found: dict[str, set[str]] = {"project_name": set(), "project_code": set(), "lot": set()}
    evidence: list[dict] = []
    for info in doc.pages:
        for line in info.text.splitlines():
            line = line.strip()
            if not line:
                continue
            hit = re.search(r"(?:项目名称|采购项目名称|项目)[:：]\s*(.+)$", line)
            if hit and "编号" not in line[:hit.start(1)]:
                name = _norm_token(hit.group(1))
                if name:
                    found["project_name"].add(name)
                    evidence.append(_source_ref(doc, info.page, line))
            hit = re.search(r"项目编号[:：]\s*([A-Za-z0-9][A-Za-z0-9_-]*)", line)
            if hit:
                found["project_code"].add(hit.group(1))
                evidence.append(_source_ref(doc, info.page, line))
            hit = re.search(r"(?:标段|包件)[:：]\s*(.+)$", line)
            if hit:
                lot = _norm_token(hit.group(1))
                if lot:
                    found["lot"].add(lot)
                    evidence.append(_source_ref(doc, info.page, line))
            elif re.search(r"第[一二三四五六七八九十\d]+标段", line):
                lot = re.search(r"第[一二三四五六七八九十\d]+标段", line).group(0)
                found["lot"].add(lot)
    conflicting = tuple(n for n, vals in found.items() if len(vals) > 1)

    def pick(name):
        vals = found[name]
        return next(iter(vals)) if len(vals) == 1 else None

    return ScopeTokens(project_name=pick("project_name"),
                       project_code=pick("project_code"), lot=pick("lot"),
                       evidence=tuple(evidence), conflicting_fields=conflicting)


def assess_scope_compatibility(main_doc: PdfDoc, addendum_doc: PdfDoc) -> ScopeAssessment:
    """Compatible only with a shared strong identifier; dates never count.

    Strong proof is a shared project code or project name. A shared lot
    alone is weak (the same lot label recurs across projects). Any field
    present on both sides with different values is a conflict.
    """
    main = extract_scope_tokens(main_doc)
    other = extract_scope_tokens(addendum_doc)
    shared: list[str] = []
    conflicting: list[str] = []
    strong = False
    for name in ("project_name", "project_code", "lot"):
        a, b = getattr(main, name), getattr(other, name)
        if a and b:
            if a == b:
                shared.append(name)
                if name in ("project_name", "project_code"):
                    strong = True
            else:
                conflicting.append(name)
    if main.conflicting_fields or other.conflicting_fields:
        conflicting.extend(main.conflicting_fields)
        conflicting.extend(other.conflicting_fields)
        strong = False
    if conflicting:
        status = "incompatible"
    elif strong:
        status = "compatible"
    else:
        status = "unknown"
    return ScopeAssessment(
        status=status, shared_fields=tuple(shared),
        conflicting_fields=tuple(sorted(set(conflicting))),
        main_tokens=main, addendum_tokens=other,
        sources=main.evidence + other.evidence)


@dataclass(frozen=True)
class ReplacementClaim:
    target_rule_id: str = ""
    target_material_key: str | None = None
    replacement_rule: Rule | None = None
    origin: str = "explicit_pattern"  # explicit_pattern | typed
    verified: bool = False
    source_label: str = ""
    source_file: str = ""
    source_sha256: str = ""
    supersession_sources: tuple[dict, ...] = ()
    replacement_sources: tuple[dict, ...] = ()
    scope: ScopeAssessment | None = None
    diagnostics: tuple[RiskDiagnostic, ...] = ()

    def to_dict(self) -> dict:
        return {
            "target_rule_id": self.target_rule_id,
            "target_material_key": self.target_material_key,
            "origin": self.origin, "verified": self.verified,
            "replacement_rule_id": self.replacement_rule.id if self.replacement_rule else None,
            "replacement_kind": self.replacement_rule.kind if self.replacement_rule else None,
            "source_label": self.source_label, "source_file": self.source_file,
            "source_sha256": self.source_sha256,
            "supersession_sources": list(self.supersession_sources),
            "replacement_sources": list(self.replacement_sources),
            "scope": self.scope.to_dict() if self.scope else None,
            "diagnostics": [d.to_dict() for d in self.diagnostics],
        }


_SUPERSEDE_RES = (
    re.compile(r"原(?P<target>[^。；\n]{1,40}?)(?:作废|失效)[^。；\n]{0,24}?"
               r"(?:替代为|改为|变更为|更正为|替换为|修改为)[:：]?\s*(?P<repl>[^。；\n]+)"),
    re.compile(r"(?P<target>[^。；\n]{1,40}?)(?:修改|变更|更正|替代|替换)(?:为|[:：])\s*"
               r"(?P<repl>[^。；\n]+)"),
)
_SUPERSEDE_VERB_RE = re.compile(
    r"(作废|失效|替代为|改为|变更为|更正为|替换为|修改为|supersedes|replaces)",
    re.IGNORECASE)


def _spec_for_term_text(text: str) -> _MaterialSpec | None:
    compact = normalize_text(text)
    for spec in MATERIAL_SPECS:
        if _has_term(compact, spec):
            return spec
    return None


def _replacement_rule_from_text(repl_text: str, spec: _MaterialSpec | None,
                                source_segment: _Segment, doc: PdfDoc) -> Rule | None:
    evidence = (EvidenceRef(role=doc.role, page=source_segment.page,
                            snippet=source_segment.text),)
    if spec is not None:
        # Classify on the replacement text itself, not the whole segment.
        probe = _Clause(fragments=(_Segment(page=source_segment.page,
                                            text=repl_text),))
        flags = _classify(probe, spec)
        if "unconditional_waiver" in flags:
            return Rule(id=spec.rule_id, kind="waived_material", mandatory=False,
                        description="补遗显式替代：该材料被免除（本地确定性解析）",
                        material_key=spec.material_key, evidence=evidence,
                        waiver_basis=(f"explicit_addendum_replacement:"
                                      f"{doc.label}:{doc_sha256(doc)}"))
        if "required" in flags or "conditional_required" in flags \
                or "conditional_waiver_legal_rep" in flags:
            kind = "conditional_material" if "conditional_required" in flags \
                else spec.default_kind
            return Rule(
                id=spec.rule_id, kind=kind, mandatory=True,
                description="补遗显式替代条款（本地确定性解析）",
                material_key=spec.material_key,
                exception_key=_LEGAL_REP_EXCEPTION
                if "conditional_waiver_legal_rep" in flags else None,
                condition_key=_SUBCONTRACT_CONDITION
                if "conditional_required" in flags else None,
                evidence=evidence)
    price = re.search(
        r"(最高限价|投标限价|限价|控制价)[^。；\d]{0,12}?"
        r"(\d{1,3}(?:,\d{3})+(?:\.\d+)?|\d+(?:\.\d+)?)\s*(万元/年|元/年|万元|元|美元/年|USD/year)?",
        repl_text)
    if price and price.group(3):
        from decimal import Decimal

        unit = price.group(3)
        currency = "USD" if unit.startswith(("美元", "USD")) else "CNY"
        return Rule(id="price_limit", kind="price_limit", mandatory=True,
                    description="补遗显式替代限价（本地确定性解析）",
                    amount=Decimal(price.group(2).replace(",", "")),
                    unit=unit, currency=currency, evidence=evidence)
    return None


def detect_explicit_replacements(addendum_doc: PdfDoc, main_doc: PdfDoc,
                                 *, main_rules=(),
                                 scope_assessment: ScopeAssessment | None = None) -> tuple[ReplacementClaim, ...]:
    """Narrow explicit supersession patterns in one addendum document.

    A claim exists only where the addendum text itself names a target and
    a replacement verb (作废/替代为/修改为…). Later date alone never
    creates a claim. Scope compatibility is assessed, not assumed; a
    scope owner may inject its assessed compatibility proof via
    ``scope_assessment`` instead of the local token check.
    """
    scope = scope_assessment or assess_scope_compatibility(main_doc, addendum_doc)
    claims: list[ReplacementClaim] = []
    seen: set[tuple[int, str, str]] = set()
    for page_segs in _segments(addendum_doc).values():
        for seg in page_segs:
            for pattern in _SUPERSEDE_RES:
                hit = pattern.search(seg.text)
                if not hit:
                    continue
                target_text = hit.group("target")
                repl_text = hit.group("repl").strip()
                key = (seg.page, target_text, repl_text)
                if key in seen:
                    continue
                seen.add(key)
                spec = _spec_for_term_text(target_text) or _spec_for_term_text(repl_text)
                rule = _replacement_rule_from_text(repl_text, spec, seg, addendum_doc)
                target_rule_id = ""
                for main_rule in main_rules:
                    if main_rule.id in target_text:
                        target_rule_id = main_rule.id
                        break
                diags: list[RiskDiagnostic] = []
                if rule is None:
                    diags.append(_diag(
                        "unsupported_replacement_pattern",
                        "explicit supersession names a replacement outside the "
                        "supported waiver/required/price patterns",
                        "supply a typed replacement rule grounded in the "
                        "addendum text, then re-run",
                        [_source_ref(addendum_doc, seg.page, seg.text)]))
                claims.append(ReplacementClaim(
                    target_rule_id=target_rule_id,
                    target_material_key=spec.material_key if spec else None,
                    replacement_rule=rule, origin="explicit_pattern",
                    verified=rule is not None,
                    source_label=addendum_doc.label,
                    source_file=addendum_doc.file_name,
                    source_sha256=doc_sha256(addendum_doc),
                    supersession_sources=(
                        _source_ref(addendum_doc, seg.page, seg.text),),
                    replacement_sources=(
                        _source_ref(addendum_doc, seg.page, seg.text),),
                    scope=scope, diagnostics=tuple(diags)))
                break
    return tuple(claims)


@dataclass(frozen=True)
class SupersessionRecord:
    target_rule_id: str
    status: str  # applied | unknown
    reason: str
    original_sources: tuple[dict, ...] = ()
    replacement_sources: tuple[dict, ...] = ()
    scope_status: str = "unknown"

    def to_dict(self) -> dict:
        return {
            "target_rule_id": self.target_rule_id, "status": self.status,
            "reason": self.reason,
            "original_sources": list(self.original_sources),
            "replacement_sources": list(self.replacement_sources),
            "scope_status": self.scope_status,
        }


@dataclass(frozen=True)
class SupersessionResolution:
    rules: tuple[Rule, ...] = ()
    conflict_rule_ids: frozenset[str] = frozenset()
    diagnostics: tuple[RiskDiagnostic, ...] = ()
    records: tuple[SupersessionRecord, ...] = ()
    instances: tuple[tuple[Rule, PdfDoc], ...] = ()
    citations_by_rule: dict = field(default_factory=dict)

    def to_dict(self) -> dict:
        return {
            "conflict_rule_ids": sorted(self.conflict_rule_ids),
            "diagnostics": [d.to_dict() for d in self.diagnostics],
            "records": [r.to_dict() for r in self.records],
            "citations_by_rule": {
                k: v for k, v in self.citations_by_rule.items()},
        }


def _original_sources(instances) -> list[dict]:
    return [_source_ref(d, e.page, e.snippet) for _r, d in instances
            for e in _r.evidence]


def resolve_supersession(main_instances, claims, main_doc: PdfDoc,
                         addendum_docs: dict[str, PdfDoc],
                         scope_by_label: dict[str, ScopeAssessment] | None = None) -> SupersessionResolution:
    """Apply explicit replacements only with compatible-scope proof.

    No later-wins guessing: unverified, unsupported, ambiguous-target, or
    scope-unproven/incompatible claims keep the original rule, mark the
    target conflicted (finding unknown), and preserve both citations.
    """
    unique: dict[str, tuple[Rule, PdfDoc]] = {}
    instances_by_id: dict[str, list[tuple[Rule, PdfDoc]]] = {}
    order: list[str] = []
    for rule, doc in main_instances:
        instances_by_id.setdefault(rule.id, []).append((rule, doc))
        if rule.id not in unique:
            unique[rule.id] = (rule, doc)
            order.append(rule.id)
    by_target: dict[str, list[ReplacementClaim]] = {}
    diagnostics: list[RiskDiagnostic] = []
    records: list[SupersessionRecord] = []
    matched_targets: set[str] = set()
    for claim in claims:
        diagnostics.extend(claim.diagnostics)
        target_ids: list[str] = []
        if claim.target_rule_id and claim.target_rule_id in unique:
            target_ids = [claim.target_rule_id]
        elif claim.target_material_key:
            target_ids = [rid for rid, (r, _d) in unique.items()
                          if r.material_key == claim.target_material_key]
        elif claim.replacement_rule and claim.replacement_rule.material_key:
            target_ids = [rid for rid, (r, _d) in unique.items()
                          if r.material_key == claim.replacement_rule.material_key]
        sources = list(claim.supersession_sources) + list(claim.replacement_sources)
        if not target_ids:
            diagnostics.append(_diag(
                "supersession_target_not_found",
                "explicit replacement names no rule in the main document",
                "cite the target rule id or material exactly as the main "
                "document states it, then re-run", sources))
            continue
        if len(target_ids) > 1:
            for rid in target_ids:
                matched_targets.add(rid)
            diagnostics.append(_diag(
                "supersession_target_ambiguous",
                f"replacement matches multiple rules {sorted(target_ids)}; "
                "no target is chosen",
                "name the exact target rule in the addendum, then re-run",
                sources + _original_sources([unique[r] for r in target_ids])))
            continue
        by_target.setdefault(target_ids[0], []).append(claim)

    effective: dict[str, Rule] = {rid: unique[rid][0] for rid in order}
    # Every instance per id stays available for grounding, so a rule
    # quoted by both the model and the backstop (or in main and an
    # addendum) keeps all of its citations unless a replacement applies.
    effective_instances: dict[str, list[tuple[Rule, PdfDoc]]] = {
        rid: list(instances_by_id[rid]) for rid in order}
    conflicts: set[str] = set(matched_targets)
    citations: dict[str, list[dict]] = {}
    for target_id, target_claims in by_target.items():
        original_rule, original_doc = unique[target_id]
        seen_sources: set[tuple] = set()
        original_sources = []
        for source in _original_sources(instances_by_id[target_id]):
            key = (source.get("label"), source.get("sha256"),
                   source.get("page"), source.get("snippet"))
            if key not in seen_sources:
                seen_sources.add(key)
                original_sources.append(source)
        matched_targets.add(target_id)
        replacements = [c for c in target_claims if c.replacement_rule]
        all_repl_sources: list[dict] = []
        for c in target_claims:
            all_repl_sources += list(c.supersession_sources)
            all_repl_sources += list(c.replacement_sources)
            if c.scope:
                all_repl_sources += list(c.scope.sources)
        citations[target_id] = original_sources + all_repl_sources
        semantics = {_semantic_key(replace(c.replacement_rule, id=target_id))
                     for c in replacements if c.replacement_rule}
        unverified = [c for c in target_claims
                      if c.origin != "explicit_pattern" or not c.verified
                      or not c.replacement_rule
                      or not (getattr(c.replacement_rule, "waiver_basis", None)
                              or c.replacement_rule.kind != "waived_material")]
        scope_statuses = {
            (scope_by_label or {}).get(c.source_label, c.scope).status
            if (scope_by_label or {}).get(c.source_label, c.scope) else "unknown"
            for c in target_claims}
        reason = ""
        applied = False
        if len(semantics) > 1:
            reason = "conflicting_replacement_rules"
        elif unverified:
            reason = "replacement_unverified_or_unsupported"
        elif scope_statuses != {"compatible"}:
            reason = "scope_incompatible" if "incompatible" in scope_statuses \
                else "scope_unproven"
        else:
            applied = True
            reason = "explicit_replacement_applied"
        if applied:
            claim = replacements[0]
            new_rule = replace(claim.replacement_rule, id=target_id)
            effective[target_id] = new_rule
            add_doc = addendum_docs.get(claim.source_label)
            if add_doc is None:
                applied = False
                reason = "replacement_source_document_missing"
                conflicts.add(target_id)
                diagnostics.append(_diag(
                    "supersession_source_missing",
                    "replacement source document was not supplied for grounding",
                    "supply the addendum document named by the claim, then re-run",
                    all_repl_sources))
                effective_instances[target_id] = list(instances_by_id[target_id])
            else:
                effective_instances[target_id] = [(new_rule, add_doc)]
        else:
            conflicts.add(target_id)
            both_instances: list[tuple[Rule, PdfDoc]] = list(instances_by_id[target_id])
            for c in replacements:
                add_doc = addendum_docs.get(c.source_label)
                if add_doc is not None:
                    both_instances.append(
                        (replace(c.replacement_rule, id=target_id), add_doc))
            effective_instances[target_id] = both_instances
            diagnostics.append(_diag(
                f"supersession_{reason}",
                f"replacement for {target_id} was not applied ({reason}); "
                "the original rule is kept and the finding stays unknown",
                "supply explicit applicable replacement proof with compatible "
                "project scope, or resolve the conflict from the source, "
                "then re-run",
                original_sources + all_repl_sources))
        records.append(SupersessionRecord(
            target_rule_id=target_id,
            status="applied" if applied else "unknown", reason=reason,
            original_sources=tuple(original_sources),
            replacement_sources=tuple(all_repl_sources),
            scope_status=",".join(sorted(scope_statuses))))
    for rid in matched_targets - set(by_target):
        _r, d = unique[rid]
        citations[rid] = _original_sources([(unique[rid][0], d)])
    instances: list[tuple[Rule, PdfDoc]] = []
    for rid in order:
        instances.extend(effective_instances[rid])
    return SupersessionResolution(
        rules=tuple(effective[rid] for rid in order),
        conflict_rule_ids=frozenset(conflicts),
        diagnostics=tuple(diagnostics), records=tuple(records),
        instances=tuple(instances), citations_by_rule=citations)


# --------------------------------------------------------------------------
# (3) Scanned-image candidates: parse, assess, promote, explicit crop
# --------------------------------------------------------------------------


def parse_image_candidates(raw_candidates, doc: PdfDoc):
    """Boundary-parse raw live/fake candidates against one supplied doc.

    One malicious or malformed candidate yields a diagnostic and is
    dropped; it never crashes the batch and never promotes a field.
    A guessed/invalid expiry drops the whole candidate (fail closed),
    while a well-formed expiry is reported separately from entity and
    readable in the assessment. Non-boolean flags nullify only that flag.
    """
    diagnostics: list[RiskDiagnostic] = []
    if raw_candidates is None:
        return (), ()
    if not isinstance(raw_candidates, list):
        return (), (_diag(
            "image_candidates_not_a_list",
            "image_candidates must be a list; ignoring model-supplied value",
            "fix the adapter response shape, then re-run"),)
    candidates: list[ImageCandidate] = []
    seen_ids: set[str] = set()
    for index, raw in enumerate(raw_candidates):
        ctx = f"image_candidates[{index}]"
        if not isinstance(raw, dict):
            diagnostics.append(_diag(
                "image_candidate_not_an_object",
                f"{ctx} is not an object; candidate dropped",
                "fix the adapter response, then re-run"))
            continue
        cleaned = dict(raw)
        fields = raw.get("apparent_fields")
        if isinstance(fields, dict):
            fields = dict(fields)
            expiry = fields.get("expiry_date")
            if expiry is not None:
                try:
                    parse_iso_date(expiry, f"{ctx}.expiry_date")
                except ValueError:
                    diagnostics.append(_diag(
                        "invalid_or_guessed_expiry_date",
                        f"{ctx}: expiry_date is not a real YYYY-MM-DD date; "
                        "candidate dropped, never clearance",
                        "read the expiry from the image or supply supporting "
                        "text/a bound confirmation, then re-run",
                        [_source_ref(doc, _safe_page(raw.get("page"), doc), "")]))
                    continue
            for flag in ("readable", "apparent_seal_present",
                         "apparent_signature_present"):
                if fields.get(flag) is not None and not isinstance(fields.get(flag), bool):
                    diagnostics.append(_diag(
                        "invalid_apparent_flag",
                        f"{ctx}: {flag} must be true/false/null; treated as unknown",
                        "report only visible appearance, then re-run"))
                    fields[flag] = None
            for text_field in ("document_type", "entity_name", "lot"):
                if fields.get(text_field) is not None \
                        and not isinstance(fields.get(text_field), str):
                    diagnostics.append(_diag(
                        "invalid_apparent_field",
                        f"{ctx}: {text_field} must be a string or null; "
                        "treated as unknown",
                        "report only visibly written text, then re-run"))
                    fields[text_field] = None
            cleaned["apparent_fields"] = fields
        try:
            candidate = parse_image_candidate(cleaned, ctx, doc=doc)
        except ValueError as exc:
            code = _candidate_error_code(str(exc))
            diagnostics.append(_diag(
                code, f"{ctx}: {exc}; candidate dropped, never promoted",
                "fix the candidate source/bbox/page fields, then re-run"))
            continue
        if candidate.id in seen_ids:
            diagnostics.append(_diag(
                "duplicate_image_candidate_id",
                f"{ctx}: duplicate candidate id {candidate.id!r}; dropped",
                "use one stable id per apparent region, then re-run"))
            continue
        seen_ids.add(candidate.id)
        candidates.append(candidate)
    return tuple(candidates), tuple(diagnostics)


def _safe_page(value, doc: PdfDoc) -> int:
    if isinstance(value, int) and not isinstance(value, bool) \
            and doc.page_info(value) is not None:
        return value
    return doc.pages[0].page if doc.pages else 1


def _candidate_error_code(message: str) -> str:
    low = message.lower()
    if "unknown field" in low or "unknown apparent" in low:
        return "unsafe_or_unknown_candidate_field"
    if "source_sha256" in low:
        return "candidate_source_hash_mismatch"
    if "source_label" in low:
        return "candidate_source_label_mismatch"
    if "source_file" in low:
        return "candidate_source_file_mismatch"
    if "bbox" in low:
        return "invalid_candidate_bbox"
    if "page" in low:
        return "candidate_page_out_of_range"
    if "role" in low:
        return "candidate_role_mismatch"
    return "malformed_image_candidate"


@dataclass(frozen=True)
class CropResult:
    png_bytes: bytes
    png_sha256: str
    params: dict

    def to_dict(self) -> dict:
        """JSON-safe params only; PNG bytes never enter a JSON report."""
        return dict(self.params)


def get_candidate_crop(candidate: ImageCandidate, doc: PdfDoc,
                       scale: float = 1.5) -> CropResult:
    """Explicit evidence request: render one bounded crop on demand.

    Verifies the candidate names this exact doc/hash/page first. This is
    the only path that returns image bytes; assessments carry params only.
    """
    source, reason = verify_candidate_source(candidate, doc)
    if source is None:
        raise ValueError(f"cannot crop unverified candidate: {reason}")
    png = render_page_crop_png(doc.path, candidate.page, candidate.bbox,
                               scale=scale)
    digest = hashlib.sha256(png).hexdigest()
    params = {
        "source_label": doc.label, "source_file": doc.file_name,
        "source_sha256": doc_sha256(doc), "page": candidate.page,
        "bbox": candidate.bbox.to_dict(), "scale": float(scale),
        "crop_png_sha256": digest, "crop_png_bytes": len(png),
    }
    return CropResult(png_bytes=png, png_sha256=digest, params=params)


def _candidate_entry_from_report(report: dict, candidate_id: str) -> dict:
    entries = report.get("image_candidates") if isinstance(report, dict) else None
    if not isinstance(entries, list):
        raise ValueError("report has no image_candidates list")
    for entry in entries:
        if isinstance(entry, dict) and entry.get("candidate_id", entry.get("id")) == candidate_id:
            return entry
    raise ValueError(f"candidate {candidate_id!r} not found in report")


def crop_candidate_from_report(report: dict, candidate_id: str,
                               docs_by_label: dict[str, PdfDoc],
                               *, scale: float = 1.5) -> CropResult:
    """Recover one candidate crop from a report-shaped dict.

    Shared helper behind the future ``bidgate report crop`` CLI (added
    after the scope/report owner lands). Supports assessment entries
    (``candidate_id``/``source``/``fields``) and raw candidate entries
    (``id``/``apparent_fields``). The source hash carried in the report
    must match the current supplied document for that label; a changed
    file, wrong label, or unknown candidate refuses the crop.
    """
    entry = _candidate_entry_from_report(report, candidate_id)
    source = entry.get("source") if isinstance(entry.get("source"), dict) else entry
    label = source.get("label") or source.get("source_label") or entry.get("source_label")
    doc = docs_by_label.get(label) if label else None
    if doc is None:
        raise ValueError(f"source document for label {label!r} was not supplied")
    if "apparent_fields" in entry:
        raw = {
            "id": candidate_id, "material_key": entry.get("material_key"),
            "page": source.get("page", entry.get("page")),
            "bbox": source.get("bbox", entry.get("bbox")),
            "apparent_fields": entry.get("apparent_fields") or {},
            "source_sha256": source.get("sha256") or source.get("source_sha256") or "",
        }
    else:
        fields = entry.get("fields") or {}
        seal = entry.get("seal_signature_appearance") or {}
        raw = {
            "id": candidate_id, "material_key": entry.get("material_key"),
            "page": source.get("page"), "bbox": source.get("bbox"),
            "apparent_fields": {
                "document_type": (fields.get("document_type") or {}).get("apparent"),
                "entity_name": (fields.get("entity_name") or {}).get("apparent"),
                "expiry_date": (fields.get("expiry_date") or {}).get("apparent"),
                "lot": (fields.get("lot") or {}).get("apparent"),
                "readable": entry.get("readable"),
                "apparent_seal_present": seal.get("apparent_seal_present"),
                "apparent_signature_present": seal.get("apparent_signature_present"),
            },
            "source_sha256": source.get("sha256") or "",
        }
    candidate = parse_image_candidate(raw, f"report candidate {candidate_id}", doc=doc)
    return get_candidate_crop(candidate, doc, scale=scale)


def write_candidate_crop_from_report(report: dict, candidate_id: str,
                                     docs_by_label: dict[str, PdfDoc],
                                     output_path,
                                     *, scale: float = 1.5,
                                     overwrite: bool = False) -> dict:
    """Verified crop written only after hash/report checks pass."""
    import pathlib as _pathlib

    result = crop_candidate_from_report(report, candidate_id, docs_by_label,
                                        scale=scale)
    out = _pathlib.Path(output_path)
    if out.exists() and not overwrite:
        raise FileExistsError(f"crop output exists: {out}")
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_bytes(result.png_bytes)
    return {"path": str(out), **result.params}


_ENTITY_RE = re.compile(r"(?:授权代表|被授权人|投标人)[:：]([^\s。；，,|]+)")
_EXPIRY_RE = re.compile(r"(?:有效期至|到期日|有效期截止)[：:]?\s*(\d{4}-\d{2}-\d{2})")
_LOT_RE = re.compile(r"(?:标段|包件)[:：]([^\s。；，,|]+)")


def _confirmation_matches(conf: ImageFieldConfirmation,
                          candidate: ImageCandidate) -> bool:
    return (
        conf.source_sha256 == candidate.source_sha256
        and conf.source_label == candidate.source_label
        and conf.page == candidate.page
        and conf.bbox.to_dict() == candidate.bbox.to_dict()
        and conf.value.strip() == (candidate.field_value(conf.field) or "").strip()
    )


def _confirmation_conflicts(conf: ImageFieldConfirmation,
                            candidate: ImageCandidate) -> bool:
    return (
        conf.source_sha256 == candidate.source_sha256
        and conf.source_label == candidate.source_label
        and conf.page == candidate.page
        and conf.bbox.to_dict() == candidate.bbox.to_dict()
        and conf.field in IMAGE_CANDIDATE_FIELDS
        and candidate.field_value(conf.field) is not None
        and conf.value.strip() != (candidate.field_value(conf.field) or "").strip()
    )


@dataclass
class CandidateAssessment:
    candidate: ImageCandidate
    source_verified: bool
    source: dict
    fields: dict
    status: str
    promotion_status: str
    diagnostics: tuple[RiskDiagnostic, ...] = ()
    supporting_grounded: tuple[dict, ...] = ()

    def field_status(self, field_name: str) -> str:
        return self.fields[field_name]["status"]

    def to_dict(self) -> dict:
        return {
            "candidate_id": self.candidate.id,
            "material_key": self.candidate.material_key,
            "status": self.status,
            "promotion_status": self.promotion_status,
            "source": self.source,
            "readable": self.candidate.readable,
            "entity_status": self.fields["entity_name"]["status"],
            "expiry_status": self.fields["expiry_date"]["status"],
            "fields": self.fields,
            "seal_signature_appearance": {
                "apparent_seal_present": self.candidate.apparent_seal_present,
                "apparent_signature_present":
                    self.candidate.apparent_signature_present,
                "validity": "not_determined_out_of_scope",
            },
            "crop": {
                "available_on_request": self.source_verified,
                "api": "bidgate.risks.get_candidate_crop",
                "page": self.candidate.page,
                "bbox": self.candidate.bbox.to_dict(),
                "scale_default": 1.5,
                "crop_png_sha256": None,
                "note": "PNG bytes are returned only by an explicit crop "
                        "request; no image bytes are embedded in JSON.",
            },
            "diagnostics": [d.to_dict() for d in self.diagnostics],
        }


def assess_image_candidate(candidate: ImageCandidate, source_doc: PdfDoc,
                           supporting_instances=(),
                           confirmations=(), as_of: date | None = None) -> CandidateAssessment:
    """Report apparent fields separately; promote only with support.

    A field promotes only via (a) grounded supporting text in a supplied
    document stating the same value, or (b) a human confirmation bound to
    the exact source hash/label/page/bbox/field/value. Candidate-only
    fields stay unknown. An expired expiry (against the caller's explicit
    `as_of`) never promotes. Seal/signature appearance never promotes to
    validity.
    """
    verified_source, reason = verify_candidate_source(candidate, source_doc)
    source_verified = verified_source is not None
    source = verified_source
    diagnostics: list[RiskDiagnostic] = []
    grounded_support: list[dict] = []
    support_by_field: dict[str, list[dict]] = {f: [] for f in IMAGE_CANDIDATE_FIELDS}
    conflict_by_field: dict[str, list[dict]] = {f: [] for f in IMAGE_CANDIDATE_FIELDS}
    if source is None:
        diagnostics.append(_diag(
            reason or "candidate_source_unverified",
            "candidate does not name this exact source document/page/region; "
            "no field is promoted",
            "re-issue the candidate against the supplied document hash, "
            "then re-run", [candidate.source_dict()]))
        source = candidate.source_dict()
    verified_confirmed: set[str] = set()
    for conf in confirmations or ():
        if _confirmation_matches(conf, candidate):
            verified_confirmed.add(conf.field)
        elif _confirmation_conflicts(conf, candidate):
            conflict_by_field[conf.field].append({
                "confirmation": {"field": conf.field, "value": conf.value,
                                 "source_sha256": conf.source_sha256,
                                 "source_label": conf.source_label,
                                 "page": conf.page,
                                 "bbox": conf.bbox.to_dict()}})
    for ev, doc in supporting_instances or ():
        hit = ground(ev, doc)
        if hit is None:
            continue
        grounded_support.append(hit)
        snippet = ev.snippet
        compact_snippet = normalize_text(snippet)
        for field_name in IMAGE_CANDIDATE_FIELDS:
            apparent = candidate.field_value(field_name)
            if field_name == "entity_name":
                captures = _ENTITY_RE.findall(snippet)
                if apparent and normalize_text(apparent) in compact_snippet:
                    support_by_field[field_name].append(hit)
                elif captures and apparent and all(
                        normalize_text(c) != normalize_text(apparent)
                        for c in captures):
                    conflict_by_field[field_name].append(hit)
            elif field_name == "expiry_date":
                captures = _EXPIRY_RE.findall(snippet)
                if apparent and apparent in snippet:
                    support_by_field[field_name].append(hit)
                elif captures and apparent and apparent not in captures:
                    conflict_by_field[field_name].append(hit)
            elif field_name == "lot":
                captures = _LOT_RE.findall(snippet)
                if apparent and normalize_text(apparent) in compact_snippet:
                    support_by_field[field_name].append(hit)
                elif captures and apparent and all(
                        normalize_text(c) != normalize_text(apparent)
                        for c in captures):
                    conflict_by_field[field_name].append(hit)
            elif field_name == "document_type":
                spec = next((s for s in MATERIAL_SPECS
                             if s.material_key == candidate.material_key), None)
                terms = list(spec.terms) if spec else []
                if apparent:
                    terms.append(apparent)
                if any(normalize_text(t) in compact_snippet for t in terms if t):
                    support_by_field[field_name].append(hit)

    fields: dict[str, dict] = {}
    for field_name in IMAGE_CANDIDATE_FIELDS:
        apparent = candidate.field_value(field_name)
        status = "unknown"
        basis = "none"
        reasons: list[str] = []
        expired = None
        if apparent is None:
            reasons.append("apparent_field_missing")
        elif not source_verified:
            reasons.append("candidate_source_unverified")
        elif field_name == "expiry_date":
            try:
                expiry_date = date.fromisoformat(
                    parse_iso_date(apparent, "expiry_date"))
            except ValueError:
                reasons.append("invalid_or_guessed_expiry_date")
            else:
                if as_of is None:
                    # The written date may be supported, but without a
                    # caller reference date expiry cannot clear.
                    reasons.append("expiry_not_evaluated_no_reference_date")
                elif expiry_date < as_of:
                    expired = True
                    status = "expired"
                    reasons.append("field_expired_not_promoted")
                else:
                    expired = False
                    if field_name in verified_confirmed:
                        status, basis = "promoted", "human_confirmation"
                    elif support_by_field[field_name]:
                        status, basis = "promoted", "supporting_text"
                    else:
                        reasons.append("image_candidate_unconfirmed")
        elif conflict_by_field[field_name]:
            status = "conflict"
            reasons.append("supporting_or_confirmation_conflict")
        elif field_name in verified_confirmed:
            status, basis = "promoted", "human_confirmation"
        elif support_by_field[field_name]:
            status, basis = "promoted", "supporting_text"
        else:
            reasons.append("image_candidate_unconfirmed")
        if field_name == "expiry_date" and apparent is not None \
                and conflict_by_field[field_name] and status != "expired":
            status = "conflict"
            basis = "none"
            reasons.append("supporting_or_confirmation_conflict")
            expired = expired if expired is not None else False
        fields[field_name] = {
            "apparent": apparent,
            "readable": candidate.readable,
            "status": status,
            "basis": basis,
            "expired": expired,
            "as_of": as_of.isoformat() if as_of else None,
            "supporting_evidence": support_by_field[field_name],
            "conflicting_evidence": conflict_by_field[field_name],
            "reasons": reasons,
        }
        if status != "promoted":
            code = {
                "expired": "image_field_expired",
                "conflict": "image_field_conflict",
            }.get(status, "image_field_unconfirmed")
            diagnostics.append(_diag(
                code,
                f"{field_name} of candidate {candidate.id} stays {status}: "
                "the image reading alone does not establish the field",
                "supply grounded supporting text stating this field, or a "
                "confirmation bound to source hash/region/field/value, "
                "then re-run",
                support_by_field[field_name] + conflict_by_field[field_name]
                + ([candidate.source_dict()] if source else [])))
    if candidate.readable is None:
        diagnostics.append(_diag(
            "image_readability_unknown",
            f"candidate {candidate.id} readability is unknown",
            "confirm whether the region is readable, then re-run",
            [candidate.source_dict()]))
    promoted = [f for f, v in fields.items() if v["status"] == "promoted"]
    conflicted = [f for f, v in fields.items() if v["status"] == "conflict"]
    expired_fields = [f for f, v in fields.items() if v["status"] == "expired"]
    if conflicted:
        status, promotion = "conflict", "not_promoted"
    elif not promoted:
        status, promotion = "unknown", "not_promoted"
    elif expired_fields:
        status, promotion = "partially_promoted", "partially_promoted"
    elif fields["document_type"]["status"] == "promoted":
        status, promotion = "promoted", "promoted"
    else:
        status, promotion = "partially_promoted", "partially_promoted"
    return CandidateAssessment(
        candidate=candidate, source_verified=source_verified,
        source=source, fields=fields, status=status,
        promotion_status=promotion, diagnostics=tuple(diagnostics),
        supporting_grounded=tuple(grounded_support))



def promoted_material_fact(assessment: CandidateAssessment,
                           candidate: ImageCandidate) -> Fact | None:
    """Fact seam for the supporting-text scenario.

    Requires a verified source, a promoted document_type, no conflicted
    or expired apparent field that is present, and grounded supporting
    text evidence to cite. Confirmation-only promotion is reported in
    the assessment but yields no text-grounded Fact here.
    """
    if not assessment.source_verified:
        return None
    if assessment.fields["document_type"]["status"] != "promoted":
        return None
    for name in IMAGE_CANDIDATE_FIELDS:
        info = assessment.fields[name]
        if info["apparent"] is not None and info["status"] in ("conflict", "expired"):
            return None
        # Any apparent entity/expiry/lot that is present but unpromoted
        # (including expiry with no reference date) blocks clearance.
        if name in ("entity_name", "expiry_date", "lot") \
                and info["apparent"] is not None and info["status"] != "promoted":
            return None
    evidence: list[EvidenceRef] = []
    seen = set()
    for hit in assessment.fields["document_type"]["supporting_evidence"] \
            + assessment.fields["entity_name"]["supporting_evidence"]:
        key = (hit["role"], hit["page"], hit["snippet"])
        if key not in seen:
            seen.add(key)
            evidence.append(EvidenceRef(role=hit["role"], page=hit["page"],
                                        snippet=hit["snippet"]))
    if not evidence:
        return None
    safe_id = re.sub(r"[^A-Za-z0-9_-]+", "_", candidate.id).strip("_") or "candidate"
    # A promoted entity (agent named on the letter) establishes that the
    # legal-representative self-participation exception is not the basis
    # for presence; without a promoted entity the exception stays unknown.
    exception_applies = False \
        if assessment.fields["entity_name"]["status"] == "promoted" else None
    return Fact(id=f"image_{safe_id}", kind="material_presence",
                material_key=candidate.material_key, present=True,
                exception_applies=exception_applies,
                evidence=tuple(evidence))
