"""Evidence grounding, local to the extracting document and page.

An evidence item counts only if it was extracted from that exact
document, its role matches that document's role, and its snippet appears
verbatim (after whitespace normalization) on the cited physical page of
that same document. Evidence from another document never grounds it.
"""
from __future__ import annotations

from .models import EvidenceRef
from .pdfdoc import PdfDoc, normalize_text


def ground(evidence: EvidenceRef, doc: PdfDoc) -> dict | None:
    """Return a report-ready evidence dict if grounded on `doc`, else None."""
    if evidence.role != doc.role:
        return None
    snippet = normalize_text(evidence.snippet)
    if not snippet:
        return None
    info = doc.page_info(evidence.page)
    if info is not None and snippet in info.normalized:
        return {
            "role": evidence.role,
            "file": doc.file_name,
            "page": evidence.page,
            "snippet": evidence.snippet,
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
        for ev in item.evidence:
            hit = ground(ev, doc)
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
