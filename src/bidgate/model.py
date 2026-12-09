"""Single-model extraction boundary.

One configured model serves the whole run; there is no automatic
fallback to a different model. Two adapters implement the same seam:

- LiveAdapter: OpenAI-compatible chat-completions endpoint configured by
  BIDGATE_MODEL_BASE_URL / BIDGATE_MODEL_NAME / BIDGATE_MODEL_API_KEY.
  Scan-like (low-text) pages are also sent as PNG images.
- FakeFileAdapter (test seam): BIDGATE_MODEL_MODE=fake plus
  BIDGATE_FAKE_MODEL_FILE pointing at canned JSON keyed by role
  ("rfp"/"bid"), optionally {"error": "..."} to simulate failure.

Adapters return raw dicts; parsing into typed records happens in
models.parse_extraction at this boundary.
"""
from __future__ import annotations

import base64
import json
import os
import urllib.error
import urllib.request
from dataclasses import dataclass

from .pdfdoc import PdfDoc, render_page_png

SYSTEM_PROMPT = """\
You extract bid-compliance rules and facts from ONE document.
Return ONLY a JSON object: {"rules": [...], "facts": [...]}.
Rule kinds: price_limit, required_material, conditional_material, unsupported_check.
Fact kinds: bid_price, material_presence.
Amounts are strings; keep the unit exactly as written (for example "万元/年" or "元/年")
and the currency (for example "CNY").
For material_presence facts set present true/false/null (null = cannot tell),
exception_applies true/false/null, and condition_met true/false/null when relevant.
Every evidence item is {"role": "rfp"|"bid", "page": <physical 1-based page>,
"snippet": <verbatim copy of text on that page>}. Never invent snippets.
Extract only what this document states; do not add rules from other documents."""


class ModelError(RuntimeError):
    pass


@dataclass
class LiveAdapter:
    base_url: str
    model_name: str
    api_key: str
    timeout: float = 120.0

    def extract_document(self, doc: PdfDoc) -> dict:
        content: list[dict] = [
            {"type": "text",
             "text": f"Document role={doc.role} file={doc.file_name}. Extract now."}
        ]
        for info in doc.pages:
            content.append({
                "type": "text",
                "text": f"--- physical page {info.page} ---\n{info.text or '(no extractable text)'}",
            })
            if info.low_text:
                try:
                    png = render_page_png(doc.path, info.page)
                except Exception:
                    continue
                content.append({
                    "type": "image_url",
                    "image_url": {"url": "data:image/png;base64,"
                                + base64.b64encode(png).decode("ascii")},
                })
        payload = {
            "model": self.model_name,
            "temperature": 0,
            "messages": [
                {"role": "system", "content": SYSTEM_PROMPT},
                {"role": "user", "content": content},
            ],
        }
        req = urllib.request.Request(
            self.base_url.rstrip("/") + "/chat/completions",
            data=json.dumps(payload).encode("utf-8"),
            headers={
                "Content-Type": "application/json",
                "Authorization": f"Bearer {self.api_key}",
            },
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                body = json.loads(resp.read().decode("utf-8"))
        except Exception as exc:
            raise ModelError(f"model request failed for {doc.label}: {exc}") from exc
        try:
            text = body["choices"][0]["message"]["content"]
        except Exception as exc:
            raise ModelError(f"model response malformed for {doc.label}") from exc
        if isinstance(text, list):  # some providers return content parts
            text = "".join(part.get("text", "") for part in text if isinstance(part, dict))
        text = str(text).strip()
        if text.startswith("```"):
            text = text.strip("`")
            if text.lower().startswith("json"):
                text = text[4:].strip()
        try:
            parsed = json.loads(text)
        except Exception as exc:
            raise ModelError(f"model did not return JSON for {doc.label}") from exc
        if not isinstance(parsed, dict):
            raise ModelError(f"model JSON must be an object for {doc.label}")
        return parsed


@dataclass
class FakeFileAdapter:
    """Deterministic offline test seam. Keyed by role category."""

    data: dict

    @classmethod
    def from_file(cls, path: str) -> "FakeFileAdapter":
        try:
            with open(path, encoding="utf-8") as fh:
                data = json.load(fh)
        except Exception as exc:
            raise ModelError(f"cannot load fake model file {path}: {exc}") from exc
        if not isinstance(data, dict):
            raise ModelError("fake model file must be a JSON object keyed by role")
        return cls(data=data)

    def extract_document(self, doc: PdfDoc) -> dict:
        entry = self.data.get(doc.role)
        if entry is None:
            raise ModelError(f"fake model file has no entry for role {doc.role!r}")
        if isinstance(entry, dict) and "error" in entry:
            raise ModelError(str(entry["error"]))
        if not isinstance(entry, dict):
            raise ModelError(f"fake model entry for {doc.role!r} must be an object")
        return {"rules": entry.get("rules", []), "facts": entry.get("facts", [])}


def create_adapter(env: dict | None = None):
    """Build the single configured adapter from environment settings."""
    env = os.environ if env is None else env
    mode = (env.get("BIDGATE_MODEL_MODE") or "live").strip().lower()
    if mode in ("fake", "fake-file", "fake_file"):
        path = (env.get("BIDGATE_FAKE_MODEL_FILE") or "").strip()
        if not path:
            raise ModelError(
                "BIDGATE_MODEL_MODE=fake requires BIDGATE_FAKE_MODEL_FILE")
        return FakeFileAdapter.from_file(path)
    if mode != "live":
        raise ModelError(f"unknown BIDGATE_MODEL_MODE: {mode!r}")
    model_name = (env.get("BIDGATE_MODEL_NAME") or "").strip()
    api_key = (env.get("BIDGATE_MODEL_API_KEY") or "").strip()
    if not model_name or not api_key:
        raise ModelError(
            "live model not configured: set BIDGATE_MODEL_NAME and "
            "BIDGATE_MODEL_API_KEY (no fallback model is used)")
    base_url = (env.get("BIDGATE_MODEL_BASE_URL") or "https://api.openai.com/v1").strip()
    return LiveAdapter(base_url=base_url, model_name=model_name, api_key=api_key)


def adapter_info(adapter) -> dict:
    if isinstance(adapter, LiveAdapter):
        return {"mode": "live", "model": adapter.model_name, "base_url": adapter.base_url}
    if isinstance(adapter, FakeFileAdapter):
        return {"mode": "fake-file", "model": None, "base_url": None}
    return {"mode": "unknown", "model": None, "base_url": None}
