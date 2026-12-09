"""Evidence grounding: a snippet counts only if it appears verbatim
(after whitespace normalization) on the cited physical page."""
from __future__ import annotations

from .models import EvidenceRef
from .pdfdoc import PdfDoc, normalize_text


def ground(evidence: EvidenceRef, docs: list[PdfDoc]) -> dict | None:
    """Return a report-ready evidence dict if grounded, else None.

    RFP evidence may come from the main RFP or any addendum (same role);
    the matched file name is recorded.
    """
    snippet = normalize_text(evidence.snippet)
    if not snippet:
        return None
    for doc in docs:
        if doc.role != evidence.role:
            continue
        info = doc.page_info(evidence.page)
        if info is not None and snippet in info.normalized:
            return {
                "role": evidence.role,
                "file": doc.file_name,
                "page": evidence.page,
                "snippet": evidence.snippet,
            }
    return None


def ground_all(items, docs: list[PdfDoc], rejected: list[dict], owner_kind: str) -> dict[str, list[dict]]:
    """Map item id -> grounded evidence dicts; append rejects to `rejected`."""
    result: dict[str, list[dict]] = {}
    for item in items:
        grounded = []
        for ev in item.evidence:
            hit = ground(ev, docs)
            if hit is not None:
                grounded.append(hit)
            else:
                rejected.append({
                    "owner_kind": owner_kind,
                    "owner_id": item.id,
                    "role": ev.role,
                    "page": ev.page,
                    "snippet": ev.snippet,
                    "reason": "evidence_not_found_on_cited_page",
                })
        result[item.id] = grounded
    return result
