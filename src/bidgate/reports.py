"""Versioned durable reports: fingerprinting, persistence, verification.

A report is identified by a unique ``run_id`` (one per check execution,
safe as a file name) and fingerprinted by the canonical supplied-input
digests plus a secret-free model configuration and the schema version.
Re-running identical inputs and configuration yields the same
fingerprint under a different run id; changing one supplied byte
changes the fingerprint and makes the saved report stale.

Saved reports are only read after the requested run id passes a strict
safe-name check, so a caller-supplied key can never traverse out of the
report directory.
"""
from __future__ import annotations

import hashlib
import json
import os
import pathlib
import re
import uuid
from datetime import datetime, timezone
from urllib.parse import urlsplit, urlunsplit

SCHEMA_VERSION = 1
DEFAULT_REPORT_DIR = pathlib.Path(".bidgate") / "runs"
RUN_ID_RE = re.compile(r"^run-[A-Za-z0-9][A-Za-z0-9_-]*$")
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")

_REQUIRED_REPORT_KEYS = {"schema_version", "run_id", "fingerprint", "status",
                         "inputs", "findings", "coverage", "scope"}
_SECRET_KEY_RE = re.compile(r"(key|secret|password|token|authorization)", re.IGNORECASE)


def _jsonable(value):
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    if isinstance(value, dict):
        return {str(k): _jsonable(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_jsonable(v) for v in value]
    return str(value)


def _sanitize_url(value: str) -> str:
    """Strip userinfo, query and fragment from a URL for fingerprints.

    A configured base URL may embed credentials (``user:pass@host``) or
    a query key; neither may enter a fingerprint or a saved report.
    """
    try:
        parts = urlsplit(value)
    except Exception:
        cleaned = re.sub(r"://[^/@?#]*@", "://", value)
        return cleaned.split("?", 1)[0].split("#", 1)[0]
    if not parts.scheme or not parts.hostname:
        cleaned = re.sub(r"://[^/@?#]*@", "://", value)
        return cleaned.split("?", 1)[0].split("#", 1)[0]
    host = parts.hostname.lower()
    netloc = f"[{host}]" if ":" in host else host
    if parts.port:
        netloc += f":{parts.port}"
    return urlunsplit((parts.scheme.lower(), netloc, parts.path or "", "", ""))


def _sanitize_value(key, value):
    if isinstance(value, dict):
        return {
            str(k): _sanitize_value(k, v)
            for k, v in value.items()
            if not _SECRET_KEY_RE.search(str(k))
        }
    if isinstance(value, (list, tuple)):
        return [_sanitize_value(key, item) for item in value]
    cleaned = _jsonable(value)
    if "url" in str(key).lower() and isinstance(cleaned, str):
        cleaned = _sanitize_url(cleaned)
    return cleaned


def sanitize_model_config(model_config) -> dict:
    """Secret-free model configuration safe to fingerprint and persist."""
    if not isinstance(model_config, dict):
        return {}
    return {
        str(key): _sanitize_value(key, value)
        for key, value in model_config.items()
        if not _SECRET_KEY_RE.search(str(key))
    }


def _canonical_inputs(inputs) -> list[dict]:
    entries: list[dict] = []
    if isinstance(inputs, dict):
        # Legacy-shaped dict {rfp, bid, addenda, attachments}: only
        # identity/role/digest fields are kept, in canonical order.
        ordered = []
        if inputs.get("rfp") is not None:
            ordered.append(("rfp", "rfp", inputs["rfp"]))
        for i, item in enumerate(inputs.get("addenda") or [], 1):
            ordered.append((f"addendum{i}", "rfp", item))
        for i, item in enumerate(inputs.get("attachments") or [], 1):
            ordered.append((f"attachment{i}", "rfp", item))
        if inputs.get("bid") is not None:
            ordered.append(("bid", "bid", inputs["bid"]))
        items = [{"id": ident, "role": role, "value": value} for ident, role, value in ordered]
    else:
        items = list(inputs or [])
    for item in items:
        if isinstance(item, dict):
            value = item.get("value")
            sha = item.get("sha256")
            if sha is None and value is not None and isinstance(value, (str, pathlib.Path)):
                sha = file_sha256(value)
            entry = {
                "id": str(item.get("id") or item.get("label") or ""),
                "role": str(item.get("role") or ""),
                "sha256": sha,
            }
            if item.get("pages") is not None:
                entry["pages"] = item.get("pages")
            entries.append(entry)
    return entries


def compute_fingerprint(inputs, model_config, confirmations=None) -> str:
    """SHA-256 over canonical inputs + secret-free model config + schema."""
    payload = {
        "schema_version": SCHEMA_VERSION,
        "inputs": _canonical_inputs(inputs),
        "model": sanitize_model_config(model_config),
        "confirmations": _jsonable(confirmations) if confirmations is not None else None,
    }
    canonical = json.dumps(payload, sort_keys=True, ensure_ascii=False,
                           separators=(",", ":"), default=str).encode("utf-8")
    return hashlib.sha256(canonical).hexdigest()


def make_run_id() -> str:
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    return f"run-{stamp}-{uuid.uuid4().hex[:12]}"


def created_at_utc() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def file_sha256(path) -> str | None:
    try:
        digest = hashlib.sha256()
        with open(path, "rb") as fh:
            for chunk in iter(lambda: fh.read(65536), b""):
                digest.update(chunk)
        return digest.hexdigest()
    except Exception:
        return None


def is_safe_run_id(run_id) -> bool:
    return isinstance(run_id, str) and bool(RUN_ID_RE.match(run_id))


def _report_dir_path(report_dir) -> pathlib.Path:
    if report_dir is None:
        return DEFAULT_REPORT_DIR
    return pathlib.Path(report_dir)


def _safe_report_path(report_dir, run_id) -> pathlib.Path:
    candidate = str(run_id)
    if candidate.endswith(".json"):
        candidate = candidate[:-5]
    if not is_safe_run_id(candidate):
        raise ValueError(f"invalid run_id: {run_id!r}")
    directory = _report_dir_path(report_dir)
    path = directory / f"{candidate}.json"
    # Defense in depth on top of the safe-name check: the resolved file
    # must stay directly inside the resolved report directory.
    if path.resolve().parent != directory.resolve():
        raise ValueError(f"invalid run_id: {run_id!r}")
    return path


def persist_report(report: dict, report_dir=None) -> pathlib.Path:
    """Write ``report`` to ``<report_dir>/<run_id>.json`` atomically."""
    if not isinstance(report, dict):
        raise ValueError("report must be an object")
    run_id = report.get("run_id")
    if not is_safe_run_id(run_id):
        raise ValueError(f"report has no safe run_id: {run_id!r}")
    directory = _report_dir_path(report_dir)
    directory.mkdir(parents=True, exist_ok=True)
    target = _safe_report_path(directory, run_id)
    if target.exists():
        raise FileExistsError(f"report already exists for run_id {run_id}")
    tmp = directory / f".{run_id}.tmp-{uuid.uuid4().hex[:8]}"
    try:
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(report, fh, ensure_ascii=False, indent=2, default=str)
            fh.write("\n")
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, target)
    finally:
        if tmp.exists():
            tmp.unlink()
    return target


def _validate_report_shape(report) -> list[str]:
    if not isinstance(report, dict):
        return ["report_not_object"]
    problems: list[str] = []
    missing = sorted(_REQUIRED_REPORT_KEYS - set(report.keys()))
    if missing:
        problems.append("missing_required_keys:" + ",".join(missing))
    if report.get("schema_version") != SCHEMA_VERSION:
        problems.append("unsupported_schema_version")
    if not is_safe_run_id(report.get("run_id")):
        problems.append("invalid_run_id")
    if not isinstance(report.get("fingerprint"), str) or not report.get("fingerprint"):
        problems.append("missing_fingerprint")
    inputs = report.get("inputs")
    if not isinstance(inputs, dict) or not isinstance(inputs.get("sources"), list):
        problems.append("missing_input_sources")
        return problems
    sources = inputs["sources"]
    if not sources:
        problems.append("missing_input_sources")
        return problems
    if any(not isinstance(source, dict) for source in sources):
        problems.append("invalid_source_entry")
        return problems
    source_ids = [source.get("id") or source.get("label") for source in sources]
    for required_id in ("rfp", "bid"):
        if source_ids.count(required_id) != 1:
            problems.append(f"invalid_source_ids:{required_id}")
    if report.get("status") == "pass":
        # A pass report must prove its inputs: exactly the recorded
        # rfp/bid (checked above) plus a real digest and physical page
        # count for every source. An empty or digest-free source list
        # can never verify as a pass.
        for source in sources:
            source_id = source.get("id") or source.get("label")
            sha = source.get("sha256")
            if not isinstance(sha, str) or not _SHA256_RE.match(sha):
                problems.append(f"invalid_source_sha256:{source_id}")
            pages = source.get("pages")
            if not isinstance(pages, int) or isinstance(pages, bool) or pages < 1:
                problems.append(f"invalid_source_pages:{source_id}")
            path = source.get("path")
            if not isinstance(path, str) or not pathlib.Path(path).is_absolute():
                problems.append(f"invalid_source_path:{source_id}")
    return problems


def load_report(report_dir, run_id) -> dict:
    """Load one saved report after safe-name and shape validation."""
    path = _safe_report_path(report_dir, run_id)
    if not path.is_file():
        raise FileNotFoundError(f"saved report not found: {path}")
    with open(path, encoding="utf-8") as fh:
        report = json.load(fh)
    requested = str(run_id)[:-5] if str(run_id).endswith(".json") else str(run_id)
    if isinstance(report, dict) and report.get("run_id") and report.get("run_id") != requested:
        raise ValueError("saved report run_id does not match requested run_id")
    problems = _validate_report_shape(report)
    if problems:
        raise ValueError("saved report invalid: " + ";".join(problems))
    return report


def _sources_of(report: dict) -> list[dict]:
    inputs = report.get("inputs") if isinstance(report, dict) else None
    if isinstance(inputs, dict) and isinstance(inputs.get("sources"), list):
        return [s for s in inputs["sources"] if isinstance(s, dict)]
    return []


def verify_report(report: dict, *, check_sources: bool = True) -> dict:
    """Return a diagnostics dict for an in-memory report.

    ``valid`` means the report is internally consistent for the current
    schema; a byte-changed or deleted source makes it ``stale`` (still
    internally consistent, no longer current). ``expected_fingerprint``
    is recomputed from the digests stored in the report, so tampering
    with the stored fingerprint is detected as ``invalid``.
    """
    reasons: list[str] = []
    structural = _validate_report_shape(report)
    invalid = bool(structural)
    reasons.extend(structural)
    run_id = report.get("run_id") if isinstance(report, dict) else None
    fingerprint = report.get("fingerprint") if isinstance(report, dict) else None
    sources = _sources_of(report) if isinstance(report, dict) else []

    stored_inputs = [
        {"id": s.get("id") or s.get("label"), "role": s.get("role"),
         "sha256": s.get("sha256"), "pages": s.get("pages")}
        for s in sources
    ]
    model_config = report.get("model") if isinstance(report, dict) else None
    confirmations = report.get("confirmations") if isinstance(report, dict) else None
    expected_fingerprint = None
    if sources and isinstance(model_config, dict):
        expected_fingerprint = compute_fingerprint(stored_inputs, model_config, confirmations)
        if fingerprint and expected_fingerprint != fingerprint:
            reasons.append("fingerprint_mismatch")
            invalid = True

    source_diags: list[dict] = []
    stale = False
    current_inputs: list[dict] = []
    for source in sources:
        raw_path = source.get("path")
        entry = {
            "id": source.get("id") or source.get("label"),
            "role": source.get("role"),
            "path": raw_path,
            "exists": None,
            "sha256": None,
            "expected_sha256": source.get("sha256"),
            "match": None,
        }
        if check_sources:
            if not raw_path or not pathlib.Path(str(raw_path)).is_absolute():
                reasons.append("source_path_not_absolute")
                invalid = True
                entry["exists"] = False
            else:
                path = pathlib.Path(str(raw_path))
                entry["exists"] = path.is_file()
                if entry["exists"]:
                    entry["sha256"] = file_sha256(path)
                    entry["match"] = entry["sha256"] == source.get("sha256")
                    if entry["match"] is not True:
                        reasons.append("source_changed")
                        stale = True
                else:
                    entry["match"] = False
                    reasons.append("source_missing")
                    stale = True
        current_inputs.append({
            "id": entry["id"], "role": entry["role"],
            "sha256": entry["sha256"] if check_sources else source.get("sha256"),
            "pages": source.get("pages"),
        })
        source_diags.append(entry)

    current_fingerprint = None
    if sources and isinstance(model_config, dict) and check_sources:
        current_fingerprint = compute_fingerprint(current_inputs, model_config, confirmations)
        if stale and current_fingerprint == fingerprint:
            # Digests changed in a way the canonical payload cannot see
            # (should not happen); treat divergence above as stale only.
            pass

    if invalid:
        status = "invalid"
    elif stale:
        status = "stale"
    else:
        status = "ok"
    return {
        "valid": status == "ok",
        "stale": status == "stale",
        "status": status,
        "reasons": reasons,
        "run_id": run_id,
        "fingerprint": fingerprint,
        "expected_fingerprint": expected_fingerprint,
        "current_fingerprint": current_fingerprint,
        "sources": source_diags,
    }


def validate_saved_report(report_dir, run_id, *, check_sources: bool = True) -> dict:
    """Diagnostics for a saved run; never raises for missing/invalid runs."""
    base = {"run_id": None, "fingerprint": None, "expected_fingerprint": None,
            "current_fingerprint": None, "sources": []}
    candidate = str(run_id)
    stripped = candidate[:-5] if candidate.endswith(".json") else candidate
    if not is_safe_run_id(stripped):
        return {**base, "valid": False, "stale": False, "status": "invalid",
                "reasons": ["invalid_run_id"], "run_id": stripped or None}
    try:
        path = _safe_report_path(report_dir, stripped)
    except ValueError:
        return {**base, "valid": False, "stale": False, "status": "invalid",
                "reasons": ["invalid_run_id"], "run_id": stripped}
    if not path.is_file():
        return {**base, "valid": False, "stale": False, "status": "not_found",
                "reasons": ["report_not_found"], "run_id": stripped, "path": str(path)}
    try:
        with open(path, encoding="utf-8") as fh:
            report = json.load(fh)
    except Exception as exc:
        return {**base, "valid": False, "stale": False, "status": "invalid",
                "reasons": [f"report_unreadable: {exc}"], "run_id": stripped,
                "path": str(path)}
    if isinstance(report, dict) and report.get("run_id") and report.get("run_id") != stripped:
        return {**base, "valid": False, "stale": False, "status": "invalid",
                "reasons": ["run_id_mismatch"], "run_id": stripped,
                "fingerprint": report.get("fingerprint"), "path": str(path)}
    diagnostics = verify_report(report, check_sources=check_sources)
    diagnostics["path"] = str(path)
    return diagnostics


def latest_report(report_dir=None) -> pathlib.Path | None:
    directory = _report_dir_path(report_dir)
    if not directory.is_dir():
        return None
    candidates = [p for p in directory.glob("*.json") if is_safe_run_id(p.stem)]
    if not candidates:
        return None
    candidates.sort(key=lambda p: (p.stat().st_mtime_ns, p.name), reverse=True)
    return candidates[0]


def read_latest_report(report_dir=None, *, check_sources: bool = True) -> dict | None:
    """Latest saved report, verified before it is presented as current.

    A stale or invalid latest report raises ``ValueError`` instead of
    returning an old verdict as if it were current.
    """
    path = latest_report(report_dir)
    if path is None:
        return None
    report = load_report(_report_dir_path(report_dir), path.stem)
    diagnostics = verify_report(report, check_sources=check_sources)
    if not diagnostics["valid"]:
        raise ValueError(
            f"latest saved report is {diagnostics['status']}: "
            + ";".join(diagnostics["reasons"]))
    return report
