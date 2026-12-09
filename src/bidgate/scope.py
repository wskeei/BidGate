"""Deterministic input-scope classification from supplied document text.

Scope is decided locally from the text of the PDFs the caller actually
supplied. Model/provider output is never consulted here, and file names
never prove a category: a strong basename token (e.g. a pre-publicity
name) can only flag version uncertainty. Citations in this module use
one agreed coordinate shape everywhere -- the same flat dictionary that
grounding produces for evidence, plus the source label and absolute
path::

    {"label": ..., "role": ..., "file": basename, "path": absolute,
     "page": physical 1-based page, "snippet": line text}

Categories are ``full``, ``notice-only``, ``draft`` and ``unknown``.
``full`` is conservative: it needs at least three distinct non-TOC
structural anchors, a non-TOC tender marker, and a filled cover
identity/date signal on the main document. A table of contents that
lists a first chapter of 招标公告 is neither notice-only nor proof of
fullness. ``complete`` additionally requires every numbered referenced
attachment/addendum to be supplied (or bound in as an appendix) and no
unresolved lot/version/filename ambiguity.

Draft status is proven only by a first-page standalone status/title
line or an explicit 本招标文件为… statement on the main document; body
mentions such as 草稿箱, a cited （征求意见稿） regulation title, or
施工图纸未定稿 never prove it. Blank/placeholder cover identifiers
likewise do not prove draft -- they leave version status uncertain.
A supplied attachment/addendum clears a reference only when its own
title/identity text carries the referenced number (or, for a named
unnumbered reference, the name the referring line gives); file names,
supply order, and unrelated supplied files never clear a reference.
"""
from __future__ import annotations

import hashlib
import pathlib
import re

_NUM = r"\d+|[零一二三四五六七八九十]+"
_CN_DIGITS = {"零": 0, "一": 1, "二": 2, "三": 3, "四": 4, "五": 5,
              "六": 6, "七": 7, "八": 8, "九": 9}
_ENUM_CN = "零一二三四五六七八九十"

_STRUCTURAL = [
    ("invitation", ["投标邀请", "磋商邀请"], ["invitation to bid", "invitation to tender"]),
    ("instructions", ["投标人须知", "供应商须知"],
     ["instructions to bidders", "instructions to tenderers", "instructions to suppliers"]),
    ("qualification", ["资格与符合性审查", "符合性审查", "资格审查"],
     ["qualification criteria", "qualification review"]),
    ("format", ["投标文件格式", "响应文件格式"], ["bid format", "tender format"]),
    ("evaluation", ["评标办法", "评标标准", "磋商办法"], ["evaluation criteria", "evaluation method"]),
    ("contract", ["合同条款", "合同协议书"], ["terms of contract", "contract terms"]),
]
_TENDER_MARKERS_CN = ["招标文件", "采购文件", "竞争性磋商文件", "磋商文件"]
_TENDER_MARKERS_EN = ["tender document", "request for proposal", "request for tenders"]
_NOTICE_CN = ["采购公告", "招标公告", "竞争性磋商公告", "询价公告"]
_NOTICE_EN = ["tender notice", "procurement notice"]
_INVITATION_CN = ["投标邀请书", "投标邀请"]
_INVITATION_EN = ["invitation to bid", "invitation to tender"]
_DRAFT_SPECIFIC_CN = ["征求意见稿", "讨论稿", "未定稿"]
_FILENAME_STRONG_CN = ["预公示", "预告", "草稿", "初稿", "征求意见"]
_FILENAME_STRONG_EN = ["draft", "preliminary"]
_FILENAME_ORDINARY_CN = ["招标公告", "采购公告", "公告"]
_FILENAME_ORDINARY_EN = ["notice", "announcement"]
_COVER_IDENTITY_LABELS = ["项目名称", "采购人", "招标人", "项目编号", "招标编号",
                          "采购编号", "采购项目名称", "工程名称",
                          # English labels are matched against the
                          # whitespace-compacted line, hence no spaces.
                          "ProjectName", "Purchaser", "ProjectNo", "ProjectNumber",
                          "TenderNo", "TenderNumber", "ProcuringEntity"]

_NEXT_ACTIONS = {
    "draft_document": "Obtain the issued tender document (not a draft/pre-publicity "
                      "version) and rerun the full check.",
    "notice_only_document": "Obtain the complete tender document, not only the "
                            "procurement announcement/invitation, and rerun.",
    "scope_category_unknown": "Supply a complete tender document whose supplied "
                              "text shows its structure and cover identity, and rerun.",
    "missing_referenced_attachment": "Supply each referenced attachment PDF named "
                                     "in scope.diagnostics.missing_references via "
                                     "--attachment and rerun.",
    "missing_referenced_addendum": "Supply each referenced addendum PDF named in "
                                   "scope.diagnostics.missing_references via "
                                   "--addendum and rerun.",
    "filename_version_uncertainty": "Confirm the supplied main tender file is the "
                                    "issued version for this project (its name "
                                    "currently flags a pre-publicity/draft version), "
                                    "then supply that file and rerun.",
    "lot_mismatch": "Correct the bid to the tender lot cited in "
                    "scope.diagnostics.lots, or supply the tender document for "
                    "the lot the bid actually covers, then rerun.",
    "lot_ambiguity": "Confirm which single lot the bid covers (engine confirmations "
                     "lot) or supply tender/bid text that names the same lot set, "
                     "then rerun.",
    "version_mismatch": "Supply the tender version the bid was prepared against "
                        "(or correct the bid), then rerun the full check.",
    "version_ambiguity": "Confirm the applicable tender version (engine "
                         "confirmations version) or supply only the applicable "
                         "version set, then rerun.",
    "version_status_uncertain": "Supply the issued tender version with a filled "
                                "project identifier/date (the supplied cover has "
                                "blank/placeholder identity), then rerun.",
    "duplicate_supplied_version": "Remove the duplicate supplied file that claims "
                                  "the same addendum/attachment number with "
                                  "different bytes, then rerun.",
    "invalid_confirmation": "Fix the confirmation value/reason (a non-empty reason "
                            "is required) and rerun.",
    "input_validation_failed": "Fix the unreadable/missing input PDF paths and rerun.",
}


def _compact(text: str) -> str:
    return re.sub(r"\s+", "", text or "")


def _spaced_lower(text: str) -> str:
    return re.sub(r"\s+", " ", text or "").lower()


def _cn_to_int(token: str) -> int | None:
    token = token.strip()
    if token.isdigit():
        return int(token)
    if not token or any(ch not in _CN_DIGITS and ch != "十" for ch in token):
        return None
    if "十" not in token:
        if len(token) == 1:
            return _CN_DIGITS[token]
        return None
    left, _, right = token.partition("十")
    tens = _CN_DIGITS[left] if left else 1
    ones = _CN_DIGITS[right] if right else 0
    if len(left) > 1 or len(right) > 1:
        return None
    return tens * 10 + ones


def _norm_token(token: str) -> str | None:
    token = (token or "").strip()
    if not token:
        return None
    if token.isdigit():
        return str(int(token))
    value = _cn_to_int(token)
    if value is not None:
        return str(value)
    if len(token) == 1 and token.isalpha():
        return token.upper()
    return None


# English attachment references: a digit may follow directly
# ("attachment1"), a letter must be a separate token ("attachment A").
# The plural "attachments" must never read as Attachment S.
_EN_ATTACHMENT_REF_RE = re.compile(r"\b(?:attachment|annex)(?:\s*(\d+)|\s+([a-z]))\b")
_EN_ATTACHMENT_TITLE_RE = re.compile(r"\s*(?:attachment|annex)(?:\s*(\d+)|\s+([a-z]))\b")


def _english_attachment_norm(match) -> str | None:
    return _norm_token(match.group(1) or match.group(2))


def _citation(doc, page: int, snippet: str, signal: str | None = None) -> dict:
    path = getattr(doc, "path", None)
    abs_path = None
    file_name = ""
    if path:
        try:
            abs_path = str(pathlib.Path(path).resolve())
        except Exception:
            abs_path = str(path)
        file_name = pathlib.Path(path).name
    entry = {
        "label": getattr(doc, "label", "") or "",
        "role": getattr(doc, "role", "") or "",
        "file": file_name,
        "path": abs_path,
        "page": int(page),
        "snippet": re.sub(r"\s+", " ", snippet or "").strip()[:200],
    }
    if signal is not None:
        entry = {"signal": signal, **entry}
    return entry


class _Line:
    __slots__ = ("doc", "page", "text", "compact", "lower", "title_zone",
                 "toc_page", "page_index")

    def __init__(self, doc, page, text, title_zone, page_index):
        self.doc = doc
        self.page = page
        self.text = text
        self.compact = _compact(text)
        self.lower = _spaced_lower(text)
        self.title_zone = title_zone
        self.toc_page = False
        self.page_index = page_index

    def citation(self, signal: str | None = None) -> dict:
        return _citation(self.doc, self.page, self.text, signal)


def _is_toc_line(compact: str) -> bool:
    if re.search(r"(?:\.{3,}|…{2,}|·{3,})", compact) and re.search(r"\d{1,4}$", compact):
        return True
    if (re.match(rf"^第[{_ENUM_CN}0-9]+[章节部分]", compact)
            and re.search(r"\d{1,4}$", compact) and len(compact) <= 45):
        return True
    return False


def _doc_lines(doc) -> list[_Line]:
    lines: list[_Line] = []
    pages = list(getattr(doc, "pages", ()) or ())
    for page_index, info in enumerate(pages):
        page_no = getattr(info, "page", page_index + 1)
        raw_lines = [ln.strip() for ln in (getattr(info, "text", "") or "").splitlines()]
        raw_lines = [ln for ln in raw_lines if ln]
        toc_count = sum(1 for ln in raw_lines if _is_toc_line(_compact(ln)))
        is_toc = toc_count >= 3
        for idx, ln in enumerate(raw_lines):
            line = _Line(doc, int(page_no), ln, idx < 2, page_index)
            line.toc_page = is_toc
            lines.append(line)
    return lines


def _phrase_hits(line: _Line, cn_phrases, en_phrases) -> list[str]:
    hits = [ph for ph in cn_phrases if ph in line.compact]
    hits += [ph for ph in en_phrases if ph in line.lower]
    return hits


def _anchor_hits(line: _Line) -> list[str]:
    """Structural signals that count as anchors (heading/title lines only)."""
    matched: list[str] = []
    is_chapter = re.match(rf"^第[{_ENUM_CN}0-9]+[章节部分]", line.compact)
    is_enumerated = re.match(rf"^(?:\d+(?:\.\d+)*|[{_ENUM_CN}]+)[、.．]\s*", line.compact)
    for name, cn_phrases, en_phrases in _STRUCTURAL:
        hits = _phrase_hits(line, cn_phrases, en_phrases)
        if not hits:
            continue
        starts_with = any(line.compact.startswith(ph) for ph in cn_phrases) or \
            any(line.lower.startswith(ph) for ph in en_phrases)
        if line.title_zone or is_chapter or starts_with or (is_enumerated and len(line.compact) <= 60):
            matched.append(name)
    return matched


def _sha256_of_doc(doc) -> str | None:
    path = getattr(doc, "path", None)
    if not path:
        return None
    try:
        digest = hashlib.sha256()
        with open(path, "rb") as fh:
            for chunk in iter(lambda: fh.read(65536), b""):
                digest.update(chunk)
        return digest.hexdigest()
    except Exception:
        return None


def _generic_ref_name(compact: str, kind: str) -> str | None:
    """Name an unnumbered attachment/addendum reference actually names.

    Only an explicit name in the referring line (book-title quotes,
    parentheses, or after a colon) can later be matched against a
    supplied document's own title. A bare 见附件 carries no name.
    """
    keyword = "附件" if kind == "attachment" else r"补遗(?:文件)?"
    stop_prefixes = ("如下", "文件如下", "另行", "执行", "办理", "规定", "为准")
    patterns = [
        rf"(?:{keyword})[^《\n]{{0,12}}《([^》]{{1,30}})》",
        rf"(?:{keyword})\s*[（(]([^）)]{{1,30}})[）)]",
        rf"(?:{keyword})\s*[:：]\s*([^\s，。；、：]{{2,30}})",
    ]
    for pattern in patterns:
        match = re.search(pattern, compact)
        if match:
            name = _compact(match.group(1))
            if name and not name.startswith(stop_prefixes):
                return name
    return None


_HEADING_STRIP = "“”‘’\"'《》【】「」『』()（）[]"


def _anchored_appendix_heading(line: _Line) -> tuple[str, str] | None:
    """(normalized id, heading name) if the line is an appendix heading.

    Anchored at line start, so a heading after several header lines on
    a later page still counts. Sentence punctuation rejects prose that
    merely begins with the appendix number; without a separator (or
    whitespace in the original line) only a title-zone line may run
    straight into its name.
    """
    compact = line.compact
    if not compact or len(compact) > 60:
        return None
    if any(ch in compact for ch in "。；！？，"):
        return None
    match = re.match(rf"^附件\s*({_NUM}|[A-Za-z])", compact)
    if not match:
        return None
    norm = _norm_token(match.group(1))
    if norm is None:
        return None
    rest = compact[match.end():]
    if not rest:
        return (norm, "")
    if len(rest) >= 2 and rest[0] in "“\"《「『" and rest[-1] in "”\"》」』":
        return (norm, rest[1:-1].strip(_HEADING_STRIP))
    if rest[0] in ":：、·-—":
        name = rest.lstrip(":：、·-—").strip(_HEADING_STRIP)
        return (norm, name)
    spaced = re.match(rf"^附件\s*(?:{_NUM}|[A-Za-z])\s+(.*)$", line.text or "")
    if spaced:
        return (norm, _compact(spaced.group(1)).strip(_HEADING_STRIP))
    if line.title_zone:
        if rest.startswith("的") or "另行提供" in rest:
            return None
        return (norm, rest.strip(_HEADING_STRIP))
    return None


def _referenced_appendix_name(compact: str, end: int) -> str | None:
    """Name a numbered appendix reference actually gives, or None."""
    rest = compact[end:]
    for pattern in (r'[:：、]?[“"]([^”"]{1,40})[”"]',
                    r"[:：、]?《([^》]{1,40})》",
                    r"[:：、]?「([^」]{1,40})」"):
        match = re.match(pattern, rest)
        if match:
            return _compact(match.group(1)) or None
    match = re.match(r"[:：、]([^，。；、：！？]{2,30})", rest)
    if match:
        name = _compact(match.group(1))
        if name.startswith(("如下", "另行", "见下", "详见")):
            return None
        return name or None
    return None


def _addendum_ids_in_line(line: _Line) -> list[tuple[str, str, int, int]]:
    """(identifier, matched text, start, end) for numbered addendum refs."""
    found: list[tuple[str, str, int, int]] = []
    patterns = [
        rf"第\s*({_NUM})\s*号\s*(?:补遗|澄清)(?:文件|函)?",
        rf"(?:补遗|澄清)(?:文件|函)?\s*第\s*({_NUM})\s*号",
        rf"(?:补遗|澄清)\s*({_NUM})\s*号?",
    ]
    for pattern in patterns:
        for match in re.finditer(pattern, line.compact):
            norm = _norm_token(match.group(1))
            if norm:
                found.append((norm, match.group(0), match.start(), match.end()))
    for match in re.finditer(r"\baddendum\s*(?:no\.?\s*)?(\d+)\b", line.lower):
        found.append((match.group(1).lstrip("0") or "0", match.group(0),
                      match.start(), match.end()))
    found.sort(key=lambda item: (item[2], item[3]))
    deduped: list[tuple[str, str, int, int]] = []
    for item in found:
        if any(item[0] == kept[0] and item[2] < kept[3] and kept[2] < item[3]
               for kept in deduped):
            continue
        deduped.append(item)
    return deduped


def _normalize_confirmations(confirmations):
    """Return (usable, invalid). usable maps kind -> (id, reason)."""
    usable: dict[str, tuple[str, str]] = {}
    invalid = False
    if confirmations is None:
        return usable, False
    entries: list[tuple[str | None, object, str | None]] = []

    def _add(kind, value, reason):
        entries.append((kind, value, reason))

    def _entry_reason(item, fallback=None):
        if isinstance(item, dict):
            reason = item.get("reason") or item.get("justification") or fallback
            return str(reason) if reason else None
        return fallback

    def _entry_value(item):
        if isinstance(item, dict):
            for key in ("id", "value", "selected", "selection", "lot", "version"):
                if item.get(key) is not None:
                    return item.get(key)
            return None
        return item

    if isinstance(confirmations, dict):
        top_reason = _entry_reason(confirmations)
        if isinstance(confirmations.get("ambiguities"), list):
            for item in confirmations["ambiguities"]:
                if isinstance(item, dict):
                    kind = item.get("kind") or item.get("type")
                    _add(kind, _entry_value(item), _entry_reason(item, top_reason))
                else:
                    invalid = True
        for key, kind in (("lot", "lot"), ("selected_lot", "lot"), ("lot_id", "lot"),
                          ("version", "version"), ("selected_version", "version"),
                          ("tender_version", "version")):
            if key in confirmations:
                value = confirmations[key]
                if isinstance(value, dict):
                    _add(kind, _entry_value(value), _entry_reason(value, top_reason))
                else:
                    _add(kind, value, top_reason)
    elif isinstance(confirmations, list):
        for item in confirmations:
            if isinstance(item, dict):
                kind = item.get("kind") or item.get("type")
                _add(kind, _entry_value(item), _entry_reason(item))
            else:
                invalid = True
    else:
        return {}, True

    for kind, value, reason in entries:
        if kind not in ("lot", "version"):
            invalid = True
            continue
        norm = _norm_token(str(value)) if value is not None else None
        if norm is None or not reason or not str(reason).strip():
            invalid = True
            continue
        if kind in usable and usable[kind][0] != norm:
            invalid = True
            continue
        usable[kind] = (norm, str(reason))
    return usable, invalid


def unknown_scope(reason: str = "input_validation_failed") -> dict:
    reasons = [reason]
    if reason != "scope_category_unknown":
        reasons.append("scope_category_unknown")
    return {
        "category": "unknown",
        "complete": False,
        "reasons": reasons,
        "diagnostics": _empty_diagnostics(),
        "missing_references": [],
        "ambiguities": [],
        "confirmations_applied": [],
        "next_actions": [_NEXT_ACTIONS.get(code, "") for code in reasons],
    }


def _empty_diagnostics() -> dict:
    return {
        "category_signals": [],
        "anchors": {},
        "anchor_citations": [],
        "mentioned_signals": [],
        "cover": {"identity": [], "dates": [], "placeholders": [], "template_marker": None},
        "filename_flags": [],
        "references": [],
        "missing_references": [],
        "lots": {"rfp": [], "bid": [], "rfp_citations": {}, "bid_citations": {},
                 "declared_count": None, "status": "ok"},
        "versions": {"rfp": [], "bid": [], "rfp_citations": {}, "bid_citations": {},
                     "supersession": [], "status": "ok"},
        "ambiguities": [],
        "supplied": {"addenda": [], "attachments": []},
    }


def _sort_ids(ids) -> list[str]:
    def key(item):
        return (0, int(item)) if str(item).isdigit() else (1, str(item))
    return sorted({str(i) for i in ids}, key=key)


def classify_scope(docs, confirmations=None) -> dict:
    """Classify supplied-document scope. Purely local/deterministic."""
    docs = list(docs or [])
    usable_confirmations, invalid_confirmation = _normalize_confirmations(confirmations)
    applied: list[dict] = []

    def _label(doc):
        return getattr(doc, "label", "") or ""

    def _role(doc):
        return getattr(doc, "role", "") or ""

    main_docs = [d for d in docs if _label(d) == "rfp"]
    addenda_docs = [d for d in docs if _label(d).startswith("addendum")]
    attachment_docs = [d for d in docs if _label(d).startswith("attachment")]
    bid_docs = [d for d in docs if _role(d) == "bid" or _label(d) == "bid"]
    rfp_side = [d for d in docs if _role(d) == "rfp"] or (main_docs + addenda_docs + attachment_docs)
    if not main_docs and rfp_side:
        main_docs = [rfp_side[0]]

    lines_by_doc = {id(doc): _doc_lines(doc) for doc in docs}

    def lines_of(doc):
        return lines_by_doc.get(id(doc), [])

    diagnostics = _empty_diagnostics()
    category_signals: list[dict] = []

    # --- structural anchors, tender marker, mentions (non-TOC, rfp side) ---
    anchor_citations: dict[str, list[dict]] = {}
    mentioned: set[str] = set()
    tender_hits: list[dict] = []
    for doc in rfp_side:
        for line in lines_of(doc):
            if line.toc_page:
                continue
            for name, cn_phrases, en_phrases in _STRUCTURAL:
                if _phrase_hits(line, cn_phrases, en_phrases):
                    mentioned.add(name)
            for name in _anchor_hits(line):
                cite = line.citation(f"anchor:{name}")
                bucket = anchor_citations.setdefault(name, [])
                if cite not in bucket and len(bucket) < 3:
                    bucket.append(cite)
            if _phrase_hits(line, _TENDER_MARKERS_CN, _TENDER_MARKERS_EN):
                cite = line.citation("tender_marker")
                if cite not in tender_hits:
                    tender_hits.append(cite)
    diagnostics["anchors"] = {name: len(cites) for name, cites in sorted(anchor_citations.items())}
    flat_anchors = [cite for cites in anchor_citations.values() for cite in cites]
    diagnostics["anchor_citations"] = flat_anchors
    diagnostics["mentioned_signals"] = sorted(mentioned)
    category_signals.extend(flat_anchors)
    category_signals.extend(tender_hits[:5])

    # --- cover identity / placeholders (main doc, first two pages) ---
    cover = diagnostics["cover"]
    if main_docs:
        main = main_docs[0]
        main_lines = lines_of(main)
        _code_labels = ("项目编号", "招标编号", "采购编号", "ProjectNo",
                        "ProjectNumber", "TenderNo", "TenderNumber")
        for line_idx, line in enumerate(main_lines):
            if line.page_index >= 2:
                continue
            if "示范文本" in line.compact and cover["template_marker"] is None:
                cover["template_marker"] = line.citation("template_marker")
            # Cover fields are field heads only: a label at line start, or
            # a label with a colon following an earlier field on the same
            # combined cover line. Body prose that merely ends in a label
            # word (…对于因采购人) and numbered section headings
            # (一、项目名称) are not cover fields and never read as blank.
            # Every qualified label on the line is observed: a filled
            # 项目名称 must not hide a blank/placeholder 项目编号.
            numbered_heading = bool(re.match(
                rf"^(?:\d+|[{_ENUM_CN}]+)[、.．]", line.compact))
            identity_on_line = False
            if not numbered_heading:
                for label in _COVER_IDENTITY_LABELS:
                    for match in re.finditer(
                            rf"{re.escape(label)}(?P<sep>[:：]?)(?P<value>.*)$",
                            line.compact):
                        at_start = match.start() == 0
                        has_colon = bool(match.group("sep"))
                        prefix = line.compact[:match.start()]
                        combined_field = bool(
                            not at_start and has_colon and any(
                                re.search(rf"{re.escape(other)}\s*[:：]", prefix)
                                for other in _COVER_IDENTITY_LABELS if other != label))
                        if not at_start and not combined_field:
                            continue
                        raw_value = match.group("value")
                        # Truncate at the next field head on a combined line.
                        cut = len(raw_value)
                        for other in _COVER_IDENTITY_LABELS:
                            if other == label:
                                continue
                            nxt = re.search(rf"{re.escape(other)}[:：]", raw_value)
                            if nxt:
                                cut = min(cut, nxt.start())
                        value = raw_value[:cut]
                        if at_start and not has_colon:
                            # A no-colon field head counts only inside the
                            # first cover area (physical page 1); on page 2
                            # the same shape is a heading, not a field.
                            if line.page_index > 0:
                                continue
                            if not value:
                                nxt_line = (main_lines[line_idx + 1]
                                            if line_idx + 1 < len(main_lines) else None)
                                if (nxt_line is not None and nxt_line.page == line.page
                                        and not any(nxt_line.compact.startswith(lab)
                                                  for lab in _COVER_IDENTITY_LABELS)
                                        and not re.match(
                                            rf"^(?:\d+|[{_ENUM_CN}]+)[、.．]",
                                            nxt_line.compact)):
                                    if not identity_on_line:
                                        cite = nxt_line.citation(
                                            f"cover_identity:{label}")
                                        if cite not in cover["identity"]:
                                            cover["identity"].append(cite)
                                        identity_on_line = True
                                else:
                                    cite = line.citation(f"placeholder:blank_{label}")
                                    if cite not in cover["placeholders"]:
                                        cover["placeholders"].append(cite)
                                continue
                        if not value:
                            cite = line.citation(f"placeholder:blank_{label}")
                            if cite not in cover["placeholders"]:
                                cover["placeholders"].append(cite)
                        elif re.search(r"[Xx]{2,}|某某|待定|略$", value) \
                                or value in ("XX", "XXX", "XXXX") \
                                or (label in _code_labels and re.fullmatch(
                                    r"[\[【(（]?\d{4}[\]】)）]?", value)):
                            # A code that is only a bare 4-digit year is a
                            # placeholder for review; codes merely ending
                            # in a year (with a serial part) are not flagged.
                            cite = line.citation(f"placeholder:{label}")
                            if cite not in cover["placeholders"]:
                                cover["placeholders"].append(cite)
                        elif not identity_on_line:
                            cite = line.citation(f"cover_identity:{label}")
                            if cite not in cover["identity"]:
                                cover["identity"].append(cite)
                            identity_on_line = True
            if re.search(r"\d{4}年\d{1,2}月", line.compact):
                cite = line.citation("cover_date")
                if cite not in cover["dates"]:
                    cover["dates"].append(cite)
            elif "年月" in line.compact and not re.search(r"\d", line.compact) \
                    and len(line.compact) <= 30:
                cite = line.citation("placeholder:blank_date")
                if cite not in cover["placeholders"]:
                    cover["placeholders"].append(cite)
            code_match = re.search(r"[A-Za-z]{1,5}-[Xx]{2,}[A-Za-z0-9]*", line.text or "")
            if code_match:
                cite = line.citation("placeholder:code")
                if cite not in cover["placeholders"]:
                    cover["placeholders"].append(cite)
            if re.search(r"[Xx]{4,}", line.compact):
                identity_line = any(label in line.compact for label in _COVER_IDENTITY_LABELS)
                code_line = bool(re.search(r"(?:编号|名称|采购人|招标人)", line.compact))
                if identity_line or code_line:
                    cite = line.citation("placeholder:xxxx")
                    if cite not in cover["placeholders"]:
                        cover["placeholders"].append(cite)
    category_signals.extend(cover["identity"][:3])
    category_signals.extend(cover["dates"][:2])
    category_signals.extend(cover["placeholders"][:5])

    # --- proven draft status (main document, first page only) ---
    # Body mentions do not prove the tender itself is a draft: a feature
    # list may contain 草稿箱, a citation may quote an external regulation
    # titled （征求意见稿）, and an EPC body may say 施工图纸未定稿. Only a
    # first-page standalone status/title line or an explicit
    # 本招标文件为… statement proves draft status. Cover placeholders do
    # not prove draft either; they become version uncertainty below.
    draft_hits: list[dict] = []
    if main_docs:
        _draft_phrases = _DRAFT_SPECIFIC_CN + ["草稿", "初稿"]
        for line in lines_of(main_docs[0]):
            if line.page_index > 0 or line.toc_page:
                continue
            compact = line.compact
            if re.search(r"草稿箱|草稿纸", compact):
                continue
            explicit = re.search(
                r"本(?:招标文件|采购文件|磋商文件|文件)(?:为|是|属于)"
                r"[^，。；]{0,16}?(征求意见稿|讨论稿|未定稿|草稿|初稿)",
                compact)
            if explicit and not re.search(r"非(?:草稿|初稿)|不是(?:草稿|初稿)", compact):
                cite = line.citation(f"draft:{explicit.group(1)}")
                if cite not in draft_hits:
                    draft_hits.append(cite)
                continue
            standalone = None
            for phrase in _draft_phrases:
                if phrase in compact and len(compact) <= 30 and (
                        line.title_zone or compact in (phrase, f"（{phrase}）")
                        or compact.startswith(phrase) or compact.endswith(phrase)):
                    if f"非{phrase}" not in compact and f"不是{phrase}" not in compact:
                        standalone = phrase
                        break
            if standalone is None and re.search(r"(?:^|\s)draft(?:\s|$|[,.;:])", line.lower):
                stripped = line.lower.strip(" .;:,-()")
                if stripped == "draft" or (line.title_zone and len(stripped) <= 24
                                           and stripped.startswith("draft")):
                    standalone = "draft"
            if standalone:
                cite = line.citation(f"draft:{standalone}")
                if cite not in draft_hits:
                    draft_hits.append(cite)
    category_signals.extend(draft_hits[:5])

    # Cover placeholders (blank/XXXX project id, blank date) leave the
    # version status uncertain; absent a proven draft marker above they
    # must not relabel the document as a draft.
    placeholder_ambiguity = None
    if cover["placeholders"] and not draft_hits:
        placeholder_ambiguity = {
            "kind": "version",
            "detail": "Cover has a blank/placeholder project identifier or date; "
                      "version status is uncertain even though other cover "
                      "identity is filled.",
            "options": [],
            "citations": list(cover["placeholders"])[:5],
            "resolved": False,
        }

    # --- notice markers (non-TOC) ---
    notice_hits: list[dict] = []
    for doc in rfp_side:
        for line in lines_of(doc):
            if line.toc_page:
                continue
            hits = _phrase_hits(line, _NOTICE_CN, _NOTICE_EN)
            for phrase in hits:
                cite = line.citation(f"notice:{phrase}")
                if cite not in notice_hits:
                    notice_hits.append(cite)
            inv_hits = _phrase_hits(line, _INVITATION_CN, _INVITATION_EN)
            is_heading = line.title_zone or line.page_index < 2 or \
                any(line.compact.startswith(ph) for ph in _INVITATION_CN)
            if inv_hits and is_heading:
                for phrase in inv_hits:
                    cite = line.citation(f"notice:{phrase}")
                    if cite not in notice_hits:
                        notice_hits.append(cite)
    category_signals.extend(notice_hits[:5])
    diagnostics["category_signals"] = category_signals

    # --- filename flags (main doc only; never prove a category) ---
    filename_ambiguity = None
    if main_docs:
        main = main_docs[0]
        path = getattr(main, "path", None)
        name = pathlib.Path(path).name if path else ""
        lower_name = name.lower()
        compact_name = _compact(lower_name)
        for token in _FILENAME_STRONG_CN:
            if token in compact_name:
                diagnostics["filename_flags"].append(
                    {"token": token, "kind": "strong", "file": name})
        for token in _FILENAME_STRONG_EN:
            if re.search(rf"\b{token}\b", lower_name):
                diagnostics["filename_flags"].append(
                    {"token": token, "kind": "strong", "file": name})
        for token in _FILENAME_ORDINARY_CN:
            if token in compact_name:
                diagnostics["filename_flags"].append(
                    {"token": token, "kind": "ordinary", "file": name})
        for token in _FILENAME_ORDINARY_EN:
            if re.search(rf"\b{token}\b", lower_name):
                diagnostics["filename_flags"].append(
                    {"token": token, "kind": "ordinary", "file": name})
        if any(flag["kind"] == "strong" for flag in diagnostics["filename_flags"]):
            filename_ambiguity = {
                "kind": "filename_version",
                "detail": "Main tender file name flags a pre-publicity/draft version; "
                          "source text alone does not settle version status.",
                "file": name,
                "citations": [],
                "resolved": False,
            }

    # --- references to attachments / addenda ---
    def _explicit_text_ids(doc, kind: str) -> set[str]:
        """Source-backed identity of a supplied attachment/addendum.

        Only the supplied document's own title/identity text counts:
        a heading at line start, a title-zone line, a short heading
        line, or an explicit 编号 statement. File names, supply order,
        and body mentions of other documents never establish identity.
        """
        ids: set[str] = set()
        doc_lines = lines_of(doc)
        if not doc_lines:
            return ids
        first_page = min(line.page for line in doc_lines)
        for line in doc_lines:
            is_first_page = line.page == first_page
            identity_statement = "编号" in line.compact
            if kind == "attachment":
                match = re.match(rf"^附件\s*({_NUM}|[A-Za-z])", line.compact)
                if match and (line.title_zone or is_first_page):
                    norm = _norm_token(match.group(1))
                    if norm:
                        ids.add(norm)
                statement = re.search(
                    rf"(?:附件编号|附件号)\s*[:：]?\s*({_NUM}|[A-Za-z])", line.compact)
                if statement and is_first_page:
                    norm = _norm_token(statement.group(1))
                    if norm:
                        ids.add(norm)
                english = _EN_ATTACHMENT_TITLE_RE.match(line.lower)
                if english and (line.title_zone or is_first_page):
                    norm = _english_attachment_norm(english)
                    if norm:
                        ids.add(norm)
            else:
                if line.title_zone or len(line.compact) <= 40 or \
                        (identity_statement and is_first_page):
                    for identifier, _text, _s, _e in _addendum_ids_in_line(line):
                        ids.add(identifier)
        return ids

    def _title_compacts(doc) -> list[str]:
        return [line.compact for line in lines_of(doc) if line.title_zone and line.compact]

    def _supplied_info(supplied_docs, kind: str):
        infos = []
        for doc in supplied_docs:
            explicit = _explicit_text_ids(doc, kind)
            infos.append({
                "label": _label(doc),
                "explicit_ids": _sort_ids(explicit),
                "sha256": _sha256_of_doc(doc),
                "titles": _title_compacts(doc),
                "doc": doc,
            })
        return infos

    supplied_addenda = _supplied_info(addenda_docs, "addendum")
    supplied_attachments = _supplied_info(attachment_docs, "attachment")
    diagnostics["supplied"] = {
        "addenda": [{k: v for k, v in info.items() if k not in ("doc", "titles")}
                    for info in supplied_addenda],
        "attachments": [{k: v for k, v in info.items() if k not in ("doc", "titles")}
                        for info in supplied_attachments],
    }

    internal_attachment_ids: dict[str, set[str]] = {}
    for doc in rfp_side:
        ids: set[str] = set()
        for line in lines_of(doc):
            if line.title_zone:
                match = re.match(rf"^附件\s*({_NUM}|[A-Za-z])", line.compact)
                if match:
                    norm = _norm_token(match.group(1))
                    if norm:
                        ids.add(norm)
                english = _EN_ATTACHMENT_TITLE_RE.match(line.lower)
                if english:
                    norm = _english_attachment_norm(english)
                    if norm:
                        ids.add(norm)
        internal_attachment_ids[_label(doc)] = ids

    # Anchored Chinese appendix headings anywhere in the same document
    # (not only the title zone), with the name each heading carries.
    internal_headings_by_doc: dict[int, list[tuple[str, str, _Line]]] = {}
    for doc in rfp_side:
        headings: list[tuple[str, str, _Line]] = []
        for line in lines_of(doc):
            if line.toc_page or _is_toc_line(line.compact):
                continue
            heading = _anchored_appendix_heading(line)
            if heading is not None:
                headings.append((heading[0], heading[1], line))
        internal_headings_by_doc[id(doc)] = headings

    references: list[dict] = []
    seen_refs: set[tuple] = set()
    for doc in rfp_side:
        internal_ids = internal_attachment_ids.get(_label(doc), set())
        for line in lines_of(doc):
            numbered_on_line = {"attachment": False, "addendum": False}
            for match in re.finditer(rf"附件\s*({_NUM}|[A-Za-z])", line.compact):
                norm = _norm_token(match.group(1))
                if norm is None:
                    continue
                numbered_on_line["attachment"] = True
                # An anchored appendix heading bound into this same
                # document is not an external reference. Numbers compare
                # only as normalized tokens (一 == 1); letters never alias
                # to digits. Where both the reference and a heading give a
                # name, the names must match; a missing name on either
                # side leaves the identifier to govern.
                ref_name = _referenced_appendix_name(line.compact, match.end())
                own_heading = None
                if not line.toc_page and not _is_toc_line(line.compact):
                    own_heading = _anchored_appendix_heading(line)
                satisfied_internal = bool(
                    own_heading is not None and own_heading[0] == norm)
                if not satisfied_internal:
                    for h_norm, h_name, _h_line in internal_headings_by_doc.get(id(doc), []):
                        if h_norm != norm:
                            continue
                        if (ref_name is None or not h_name or h_name == ref_name
                                or h_name in ref_name or ref_name in h_name):
                            satisfied_internal = True
                            break
                key = ("attachment", norm, _label(doc), line.page, line.compact)
                if key in seen_refs:
                    continue
                seen_refs.add(key)
                references.append({
                    "kind": "attachment", "identifier": norm,
                    "reference": match.group(0),
                    "source": line.citation("reference:attachment"),
                    "satisfied_internal": bool(satisfied_internal), "_doc": doc, "_line": line,
                })
            for match in _EN_ATTACHMENT_REF_RE.finditer(line.lower):
                norm = _english_attachment_norm(match)
                if norm is None:
                    continue
                numbered_on_line["attachment"] = True
                key = ("attachment", norm, _label(doc), line.page, line.compact)
                if key in seen_refs:
                    continue
                seen_refs.add(key)
                references.append({
                    "kind": "attachment", "identifier": norm,
                    "reference": match.group(0),
                    "source": line.citation("reference:attachment"),
                    "satisfied_internal": bool(
                        (line.title_zone and match.start() == 0) or norm in internal_ids),
                    "_doc": doc, "_line": line,
                })
            for identifier, text, _s, _e in _addendum_ids_in_line(line):
                numbered_on_line["addendum"] = True
                key = ("addendum", identifier, _label(doc), line.page, line.compact, text)
                if key in seen_refs:
                    continue
                seen_refs.add(key)
                references.append({
                    "kind": "addendum", "identifier": identifier,
                    "reference": text,
                    "source": line.citation("reference:addendum"),
                    "satisfied_internal": False, "_doc": doc, "_line": line,
                })
            if not numbered_on_line["attachment"]:
                generic = re.search(
                    r"(?:见|详见|参见|另见)附件(?![0-9零一二三四五六七八九十])|附件如下|附件另行提供",
                    line.compact)
                if generic:
                    key = ("attachment", None, _label(doc), line.page, line.compact)
                    if key not in seen_refs:
                        seen_refs.add(key)
                        references.append({
                            "kind": "attachment", "identifier": None,
                            "name": _generic_ref_name(line.compact, "attachment"),
                            "reference": generic.group(0),
                            "source": line.citation("reference:attachment"),
                            "satisfied_internal": False, "_doc": doc, "_line": line,
                        })
            if not numbered_on_line["addendum"]:
                generic = re.search(
                    r"以[^，。；]{0,15}补遗[^，。；]{0,10}为准|按补遗(?:文件)?(?:执行|办理|规定)|"
                    r"(?:见|详见|参见)补遗(?:文件)?(?![0-9零一二三四五六七八九十第])",
                    line.compact)
                if generic:
                    key = ("addendum", None, _label(doc), line.page, line.compact)
                    if key not in seen_refs:
                        seen_refs.add(key)
                        references.append({
                            "kind": "addendum", "identifier": None,
                            "name": _generic_ref_name(line.compact, "addendum"),
                            "reference": generic.group(0),
                            "source": line.citation("reference:addendum"),
                            "satisfied_internal": False, "_doc": doc, "_line": line,
                        })

    supplied_by_kind = {"attachment": supplied_attachments, "addendum": supplied_addenda}
    references_out: list[dict] = []
    missing_references: list[dict] = []
    for ref in references:
        infos = supplied_by_kind[ref["kind"]]
        matched_label = None
        satisfied = bool(ref["satisfied_internal"])
        if satisfied:
            matched_label = ref["source"]["label"]
        elif ref["identifier"] is not None:
            # Numbered references clear only on a supplied document whose
            # own title/identity text carries the same normalized number.
            for info in infos:
                if ref["identifier"] in info["explicit_ids"]:
                    satisfied = True
                    matched_label = info["label"]
                    break
        elif ref.get("name"):
            # Unnumbered references clear only when the name the referring
            # line actually gives appears in the supplied document's own
            # title text (or as a bound-in appendix heading in the source
            # document). A bare 见附件 never clears from supply alone.
            name_compact = _compact(ref["name"])
            source_doc = ref.get("_doc")
            if source_doc is not None:
                for other in lines_of(source_doc):
                    if other is not ref.get("_line") and other.title_zone \
                            and name_compact in other.compact:
                        satisfied = True
                        matched_label = ref["source"]["label"]
                        break
            if not satisfied:
                for info in infos:
                    if any(name_compact in title for title in info.get("titles", [])):
                        satisfied = True
                        matched_label = info["label"]
                        break
        entry = {
            "kind": ref["kind"],
            "identifier": ref["identifier"],
            "name": ref.get("name"),
            "reference": ref["reference"],
            "source": ref["source"],
            "satisfied": satisfied,
            "matched_supplied": matched_label,
        }
        # Flat coordinates mirror the nested source citation for agents
        # that read either shape; both describe the same line.
        entry.update({k: ref["source"][k] for k in
                      ("label", "role", "file", "path", "page", "snippet")})
        references_out.append(entry)
        if not satisfied:
            missing_references.append(entry)
    diagnostics["references"] = references_out
    diagnostics["missing_references"] = missing_references

    # --- lots ---
    def _collect_lots(side_docs):
        by_id: dict[str, list[dict]] = {}
        declared: int | None = None
        for doc in side_docs:
            for line in lines_of(doc):
                if line.toc_page:
                    continue
                declared_match = re.search(rf"(?:分为|共计|共|总计)\s*({_NUM})\s*(?:个)?(?:标段|包)", line.compact)
                if declared_match:
                    norm = _norm_token(declared_match.group(1))
                    if norm and norm.isdigit():
                        declared = int(norm)
                found_ids: list[str] = []
                # Procurement-package signals only in explicit designation
                # shapes: 第X包, a parenthesized （一包）, or a 包号：/包别：
                # field. A bare mention of 包 (打包, 一包纸, 分包) never
                # guesses a lot.
                for pattern in (rf"第\s*({_NUM})\s*标段",
                                rf"标段\s*(?:号|编号)?\s*[:：]?\s*({_NUM}|[A-Za-z])",
                                rf"第\s*({_NUM})\s*包",
                                rf"[（(]\s*({_NUM})\s*包\s*[）)]",
                                rf"包号\s*[:：]\s*({_NUM})",
                                rf"包别\s*[:：]\s*({_NUM})"):
                    for match in re.finditer(pattern, line.compact):
                        norm = _norm_token(match.group(1))
                        if norm:
                            found_ids.append(norm)
                for match in re.finditer(r"\b(?:lot|package)(?:\s*(\d+)|\s+([a-z]))\b",
                                         line.lower):
                    norm = _norm_token(match.group(1) or match.group(2))
                    if norm:
                        found_ids.append(norm)
                for norm in found_ids:
                    cite = line.citation(f"lot:{norm}")
                    bucket = by_id.setdefault(norm, [])
                    if cite not in bucket:
                        bucket.append(cite)
        return by_id, declared

    rfp_lots_by_id, declared_lot_count = _collect_lots(rfp_side)
    bid_lots_by_id, _bid_declared = _collect_lots(bid_docs)
    rfp_lots = _sort_ids(rfp_lots_by_id.keys())
    bid_lots = _sort_ids(bid_lots_by_id.keys())
    lot_citations = [cite for cites in rfp_lots_by_id.values() for cite in cites] + \
        [cite for cites in bid_lots_by_id.values() for cite in cites]

    lot_status = "ok"
    lot_reason = None
    lot_ambiguity = None
    rfp_lot_set, bid_lot_set = set(rfp_lots), set(bid_lots)
    declared_one = declared_lot_count == 1
    if rfp_lot_set and bid_lot_set and rfp_lot_set.isdisjoint(bid_lot_set):
        lot_status = "mismatch"
        lot_reason = "lot_mismatch"
        lot_ambiguity = {
            "kind": "lot", "detail": "Bid lot(s) do not intersect tender lot(s).",
            "options": _sort_ids(rfp_lot_set | bid_lot_set),
            "citations": lot_citations[:8], "resolved": False,
        }
    elif rfp_lot_set == bid_lot_set:
        lot_status = "ok"
    elif not rfp_lot_set and not bid_lot_set:
        lot_status = "ok"
    elif len(rfp_lot_set) == 1 and bid_lot_set <= rfp_lot_set:
        lot_status = "ok"
    elif declared_one and len(bid_lot_set) == 1 and not rfp_lot_set:
        lot_status = "ok"
    elif len(rfp_lot_set) == 1 and not bid_lot_set:
        lot_status = "ok"
    else:
        lot_status = "ambiguous"
        lot_reason = "lot_ambiguity"
        selected = usable_confirmations.get("lot")
        resolved = False
        if selected and not invalid_confirmation:
            sel_id, sel_reason = selected
            in_bid = sel_id in bid_lot_set
            in_rfp = sel_id in rfp_lot_set
            if (in_bid and (in_rfp or not rfp_lot_set)) or (not bid_lot_set and in_rfp):
                resolved = True
                applied.append({"kind": "lot", "id": sel_id, "reason": sel_reason})
            else:
                invalid_confirmation = True
        lot_ambiguity = {
            "kind": "lot",
            "detail": "Tender/bid lot sets do not uniquely align to one lot.",
            "options": _sort_ids(rfp_lot_set | bid_lot_set),
            "citations": lot_citations[:8], "resolved": resolved,
        }
    diagnostics["lots"] = {
        "rfp": rfp_lots, "bid": bid_lots,
        "rfp_citations": rfp_lots_by_id, "bid_citations": bid_lots_by_id,
        "declared_count": declared_lot_count, "status": lot_status,
    }

    # --- versions ---
    def _collect_versions(side_docs):
        by_id: dict[str, list[dict]] = {}
        supersession: list[dict] = []
        for doc in side_docs:
            for line in lines_of(doc):
                if line.toc_page:
                    continue
                found: list[str] = []
                for pattern in (rf"第\s*({_NUM})\s*版",
                                rf"(?:版本|版次)\s*(?:[:：])?\s*({_NUM})"):
                    for match in re.finditer(pattern, line.compact):
                        norm = _norm_token(match.group(1))
                        if norm:
                            found.append(norm)
                for match in re.finditer(r"\bversion\s*[:#]?\s*(\d+)\b", line.lower):
                    found.append(match.group(1).lstrip("0") or "0")
                for norm in found:
                    cite = line.citation(f"version:{norm}")
                    bucket = by_id.setdefault(norm, [])
                    if cite not in bucket:
                        bucket.append(cite)
                if found and re.search(r"替代|取代|废止", line.compact):
                    cite = line.citation("version_supersession")
                    if cite not in supersession:
                        supersession.append(cite)
        return by_id, supersession

    rfp_versions_by_id, rfp_supersession = _collect_versions(rfp_side)
    bid_versions_by_id, bid_supersession = _collect_versions(bid_docs)
    rfp_versions = _sort_ids(rfp_versions_by_id.keys())
    bid_versions = _sort_ids(bid_versions_by_id.keys())
    version_citations = [cite for cites in rfp_versions_by_id.values() for cite in cites] + \
        [cite for cites in bid_versions_by_id.values() for cite in cites]
    rfp_version_set, bid_version_set = set(rfp_versions), set(bid_versions)
    version_status = "ok"
    version_reason = None
    version_ambiguity = None
    if rfp_version_set and bid_version_set and rfp_version_set.isdisjoint(bid_version_set):
        version_status = "mismatch"
        version_reason = "version_mismatch"
        version_ambiguity = {
            "kind": "version", "detail": "Bid version(s) do not intersect tender version(s).",
            "options": _sort_ids(rfp_version_set | bid_version_set),
            "citations": version_citations[:8], "resolved": False,
        }
    else:
        rfp_multi = len(rfp_version_set) > 1 and not rfp_supersession
        bid_multi = len(bid_version_set) > 1 and not bid_supersession
        if rfp_multi or bid_multi:
            version_status = "ambiguous"
            version_reason = "version_ambiguity"
            selected = usable_confirmations.get("version")
            resolved = False
            if selected and not invalid_confirmation:
                sel_id, sel_reason = selected
                ok_rfp = sel_id in rfp_version_set if rfp_version_set else True
                ok_bid = sel_id in bid_version_set if bid_version_set else True
                if ok_rfp and ok_bid:
                    resolved = True
                    applied.append({"kind": "version", "id": sel_id, "reason": sel_reason})
                else:
                    invalid_confirmation = True
            version_ambiguity = {
                "kind": "version",
                "detail": "Multiple tender/bid versions are mentioned without a "
                          "supersession basis in the supplied text.",
                "options": _sort_ids(rfp_version_set | bid_version_set),
                "citations": (version_citations + rfp_supersession + bid_supersession)[:8],
                "resolved": resolved,
            }
    diagnostics["versions"] = {
        "rfp": rfp_versions, "bid": bid_versions,
        "rfp_citations": rfp_versions_by_id, "bid_citations": bid_versions_by_id,
        "supersession": rfp_supersession + bid_supersession, "status": version_status,
    }

    # --- duplicate supplied version (same explicit id, different bytes) ---
    duplicate_ambiguity = None
    duplicate_citations: list[dict] = []
    for kind, infos in (("addendum", supplied_addenda), ("attachment", supplied_attachments)):
        by_explicit: dict[str, list[dict]] = {}
        for info in infos:
            for identifier in info["explicit_ids"]:
                by_explicit.setdefault(identifier, []).append(info)
        for identifier, group in by_explicit.items():
            hashes = {info["sha256"] for info in group if info["sha256"]}
            if len(group) > 1 and len(hashes) > 1:
                for info in group:
                    duplicate_citations.append({
                        "label": info["label"], "role": "rfp",
                        "file": pathlib.Path(info["doc"].path).name if info["doc"].path else "",
                        "path": str(pathlib.Path(info["doc"].path).resolve()) if info["doc"].path else None,
                        "page": 1, "snippet": f"duplicate supplied {kind} {identifier}",
                    })
                duplicate_ambiguity = {
                    "kind": "version",
                    "detail": f"Two supplied {kind} files explicitly claim {identifier} "
                              "with different bytes.",
                    "options": [identifier],
                    "citations": duplicate_citations[:8], "resolved": False,
                }
                break
        if duplicate_ambiguity:
            break

    # --- ambiguities / reasons / category ---
    ambiguities: list[dict] = []
    if filename_ambiguity:
        ambiguities.append(filename_ambiguity)
    if placeholder_ambiguity:
        ambiguities.append(placeholder_ambiguity)
    if lot_ambiguity:
        ambiguities.append(lot_ambiguity)
    if version_ambiguity:
        ambiguities.append(version_ambiguity)
    if duplicate_ambiguity:
        ambiguities.append(duplicate_ambiguity)
    diagnostics["ambiguities"] = ambiguities

    distinct_anchors = len(anchor_citations)
    cover_ok = bool(cover["identity"] or cover["dates"])
    if draft_hits:
        category = "draft"
    elif distinct_anchors >= 3 and tender_hits and cover_ok:
        category = "full"
    elif notice_hits:
        category = "notice-only"
    else:
        category = "unknown"

    reasons: list[str] = []
    if category == "draft":
        reasons.append("draft_document")
    elif category == "notice-only":
        reasons.append("notice_only_document")
    elif category == "unknown":
        reasons.append("scope_category_unknown")
    if any(ref["kind"] == "attachment" for ref in missing_references):
        reasons.append("missing_referenced_attachment")
    if any(ref["kind"] == "addendum" for ref in missing_references):
        reasons.append("missing_referenced_addendum")
    if filename_ambiguity:
        reasons.append("filename_version_uncertainty")
    if placeholder_ambiguity:
        reasons.append("version_status_uncertain")
    if lot_reason and lot_ambiguity and not lot_ambiguity["resolved"]:
        reasons.append(lot_reason)
    if version_reason and version_ambiguity and not version_ambiguity["resolved"]:
        reasons.append(version_reason)
    if duplicate_ambiguity:
        reasons.append("duplicate_supplied_version")
    if invalid_confirmation:
        reasons.append("invalid_confirmation")

    unresolved = [item for item in ambiguities if not item["resolved"]]
    complete = (category == "full" and not missing_references and not unresolved
                and "invalid_confirmation" not in reasons)

    return {
        "category": category,
        "complete": complete,
        "reasons": reasons,
        "diagnostics": diagnostics,
        "missing_references": missing_references,
        "ambiguities": ambiguities,
        "confirmations_applied": applied,
        "next_actions": [_NEXT_ACTIONS[code] for code in reasons if code in _NEXT_ACTIONS],
    }
