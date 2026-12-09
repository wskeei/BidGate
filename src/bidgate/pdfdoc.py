"""PDF loading with pypdfium2 (Apache-2.0 OR BSD-3-Clause).

Physical pages are 1-based everywhere in BidGate. A page with no
extractable text is scan-like: for the live model it is also rendered as
an image, but text grounding cannot verify it, so findings stay unknown.
"""
from __future__ import annotations

import hashlib
import io
import math
import pathlib
import re
from dataclasses import dataclass

import pypdfium2 as pdfium

LOW_TEXT = 20  # chars: below this a page is also sent to the live model as an image
MAX_CROP_SCALE = 3.0
MAX_CROP_SIDE_PX = 2400


def pdf_sha256(path: pathlib.Path) -> str:
    """SHA-256 of the exact PDF bytes, streamed (never loads whole file)."""
    digest = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


class PdfInputError(ValueError):
    pass


def normalize_text(text: str) -> str:
    return re.sub(r"\s+", "", text)


@dataclass(frozen=True)
class PageInfo:
    page: int  # physical, 1-based
    text: str
    normalized: str

    @property
    def scan_like(self) -> bool:
        return len(self.normalized) == 0

    @property
    def low_text(self) -> bool:
        return len(self.normalized) < LOW_TEXT


@dataclass(frozen=True)
class PdfDoc:
    role: str  # "rfp" or "bid"
    label: str  # e.g. "rfp", "addendum1", "bid"
    path: pathlib.Path
    pages: tuple[PageInfo, ...]
    sha256: str = ""  # filled by load_pdf; empty only for hand-built docs

    @property
    def file_name(self) -> str:
        return self.path.name

    def page_info(self, page: int) -> PageInfo | None:
        if 1 <= page <= len(self.pages):
            return self.pages[page - 1]
        return None


def load_pdf(path: pathlib.Path, role: str, label: str) -> PdfDoc:
    if not path.is_file():
        raise PdfInputError(f"input file not found: {path}")
    if path.suffix.lower() != ".pdf":
        raise PdfInputError(f"input must be a PDF file: {path}")
    try:
        doc = pdfium.PdfDocument(str(path))
    except Exception as exc:
        raise PdfInputError(f"cannot open PDF {path}: {exc}") from exc
    try:
        if len(doc) == 0:
            raise PdfInputError(f"PDF has no pages: {path}")
        pages = []
        for i in range(len(doc)):
            textpage = doc[i].get_textpage()
            text = textpage.get_text_range()
            pages.append(PageInfo(page=i + 1, text=text, normalized=normalize_text(text)))
    except PdfInputError:
        raise
    except Exception as exc:
        raise PdfInputError(f"cannot read PDF {path}: {exc}") from exc
    finally:
        doc.close()
    return PdfDoc(role=role, label=label, path=path, pages=tuple(pages),
                  sha256=pdf_sha256(path))


def render_page_png(path: pathlib.Path, page: int, scale: float = 1.5) -> bytes:
    """Render one physical page to PNG bytes (for scan-like pages)."""
    doc = pdfium.PdfDocument(str(path))
    try:
        bitmap = doc[page - 1].render(scale=scale)
        try:
            image = bitmap.to_pil()
            buf = io.BytesIO()
            image.save(buf, format="PNG")
            return buf.getvalue()
        finally:
            bitmap.close()
    finally:
        doc.close()


def _bbox_values(bbox) -> tuple[float, float, float, float]:
    if hasattr(bbox, "x0"):
        raw = (bbox.x0, bbox.y0, bbox.x1, bbox.y1)
    elif isinstance(bbox, dict):
        raw = (bbox.get("x0"), bbox.get("y0"), bbox.get("x1"), bbox.get("y1"))
    elif isinstance(bbox, (list, tuple)) and len(bbox) == 4:
        raw = tuple(bbox)
    else:
        raise PdfInputError("crop bbox must be a NormalizedBBox, dict, or 4-tuple")
    # Re-validate through the models type so bounds live in one place.
    from .models import parse_bbox

    parsed = parse_bbox(raw, "crop bbox")
    return parsed.x0, parsed.y0, parsed.x1, parsed.y1


def render_page_crop_png(path: pathlib.Path, page: int, bbox, scale: float = 1.5) -> bytes:
    """Render a bounded normalized crop of one page to PNG bytes.

    Explicit-request API: nothing renders a crop unless a caller asks for
    evidence. The same file, page, bbox and scale reproduce the same PNG.
    Raises PdfInputError for out-of-range page/bbox/scale or oversize output.
    """
    if not isinstance(page, int) or isinstance(page, bool) or page < 1:
        raise PdfInputError("crop page must be a positive integer")
    if isinstance(scale, bool) or not isinstance(scale, (int, float)) \
            or not math.isfinite(float(scale)) or not 0.25 <= float(scale) <= MAX_CROP_SCALE:
        raise PdfInputError(f"crop scale must be within [0.25, {MAX_CROP_SCALE}]")
    try:
        x0, y0, x1, y1 = _bbox_values(bbox)
    except ValueError as exc:
        raise PdfInputError(f"invalid crop bbox: {exc}") from exc
    if not path.is_file() or path.suffix.lower() != ".pdf":
        raise PdfInputError(f"crop source must be a PDF file: {path}")
    doc = pdfium.PdfDocument(str(path))
    try:
        if page > len(doc):
            raise PdfInputError(f"crop page {page} is outside the PDF ({len(doc)} pages)")
        bitmap = doc[page - 1].render(scale=float(scale))
        try:
            image = bitmap.to_pil()
        finally:
            bitmap.close()
    finally:
        doc.close()
    width, height = image.size
    left = int(round(x0 * width))
    upper = int(round(y0 * height))
    right = int(round(x1 * width))
    lower = int(round(y1 * height))
    left, upper = max(0, left), max(0, upper)
    right, lower = min(width, right), min(height, lower)
    if right - left < 1 or lower - upper < 1:
        raise PdfInputError("crop bbox resolves to an empty region at this scale")
    if right - left > MAX_CROP_SIDE_PX or lower - upper > MAX_CROP_SIDE_PX:
        raise PdfInputError("crop exceeds the bounded output size; use a smaller scale")
    crop = image.crop((left, upper, right, lower))
    buf = io.BytesIO()
    crop.save(buf, format="PNG")
    return buf.getvalue()
