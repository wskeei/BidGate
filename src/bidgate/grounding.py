"""Evidence grounding, local to the extracting document and page.

An evidence item counts only if it was extracted from that exact
document, its role matches that document's role, and its snippet appears
verbatim (after whitespace normalization) on the cited physical page of
that same document. Evidence from another document never grounds it.
"""
from __future__ import annotations

from .models import EvidenceRef
from .pdfdoc import PdfDoc, normalize_text

_SENTENCE_DELIMITERS = frozenset("。；！？\n\r")


def _expanded_snippet(text: str, normalized_snippet: str) -> str | None:
    """Return the clause in `text` that contains the snippet.

    A model may cite only the first words of a statement, for example
    ``授权书`` from ``授权书：未提供``. Verbatim substring grounding alone
    would keep that truncated quote and lose the negation that follows it.
    Expanding to the containing clause restores the full statement from
    the page itself. Returns None when the snippet is not found.
    """
    normalized_chars: list[str] = []
    index_map: list[int] = []
    for index, char in enumerate(text):
        if char.isspace():
            continue
        normalized_chars.append(char)
        index_map.append(index)
    position = "".join(normalized_chars).find(normalized_snippet)
    if position < 0:
        return None
    start = index_map[position]
    while start > 0 and text[start - 1] not in _SENTENCE_DELIMITERS:
        start -= 1
    end = index_map[position + len(normalized_snippet) - 1] + 1
    while end < len(text) and text[end] not in _SENTENCE_DELIMITERS:
        end += 1
    return " ".join(text[start:end].split()) or None


def ground(evidence: EvidenceRef, doc: PdfDoc,
           expand_to_clause: bool = False) -> dict | None:
    """Return a report-ready evidence dict if grounded on `doc`, else None.

    The grounded snippet is the cited snippet unless `expand_to_clause`
    is set. Price checks establish amounts from the cited snippet only,
    so they must not receive text the model did not cite.
    """
    if evidence.role != doc.role:
        return None
    snippet = normalize_text(evidence.snippet)
    if not snippet:
        return None
    info = doc.page_info(evidence.page)
    if info is not None and snippet in info.normalized:
        grounded = _expanded_snippet(info.text, snippet) if expand_to_clause else None
        return {
            "role": evidence.role,
            "file": doc.file_name,
            "page": evidence.page,
            "snippet": grounded or evidence.snippet,
        }
    return None


def ground_all(instances, rejected: list[dict], owner_kind: str) -> dict[str, list[dict]]:
    """Ground every (item, source_doc) instance against its source only.

    Returns item id -> deduped grounded evidence across instances (so a
    conflicting rule keeps citations from every source document), and
    appends rejects to `rejected` with the source file recorded.
    """
    result: dict[str, list[dict]] = {}
    seen: dict[str, set[tuple[str, int, str]]] = {}
    for item, doc in instances:
        result.setdefault(item.id, [])
        seen.setdefault(item.id, set())
        # Material presence is checked against the full cited clause so a
        # truncated material name cannot hide a following negation. Other
        # evidence keeps the cited snippet unchanged.
        expand = owner_kind == "fact" and getattr(item, "kind", None) == "material_presence"
        for ev in item.evidence:
            hit = ground(ev, doc, expand_to_clause=expand)
            if hit is not None:
                key = (hit["file"], hit["page"], hit["snippet"])
                if key not in seen[item.id]:
                    seen[item.id].add(key)
                    result[item.id].append(hit)
            else:
                rejected.append({
                    "owner_kind": owner_kind,
                    "owner_id": item.id,
                    "role": ev.role,
                    "page": ev.page,
                    "snippet": ev.snippet,
                    "source_file": doc.file_name,
                    "reason": "evidence_not_found_on_cited_page",
                })
    return result
