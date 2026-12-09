"""PDF loading with pypdfium2 (Apache-2.0 OR BSD-3-Clause).

Physical pages are 1-based everywhere in BidGate. A page with no
extractable text is scan-like: for the live model it is also rendered as
an image, but text grounding cannot verify it, so findings stay unknown.
"""
from __future__ import annotations

import io
import pathlib
import re
from dataclasses import dataclass

import pypdfium2 as pdfium

LOW_TEXT = 20  # chars: below this a page is also sent to the live model as an image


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
    return PdfDoc(role=role, label=label, path=path, pages=tuple(pages))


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
