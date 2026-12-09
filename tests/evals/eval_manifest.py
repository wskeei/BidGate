"""Manifest loading, validation, freezing and project-level splits.

A manifest is plain JSON with ``schema: 1``. It names cases, the files
each case needs, and the ground truth the scorer compares a CLI report
against. Paths are always relative to the corpus root passed at run
time. Absolute paths never belong in a frozen manifest, so the same
private manifest stays valid when the corpus root moves.

Public synthetic cases live in ``manifest.public.json`` and resolve
against the repository root. External private cases use the same shape
(see ``private-label-template.json``) and resolve against a corpus root
outside the checkout. Real tender text stays in the external file.
"""
from __future__ import annotations

import hashlib
import json
import pathlib
import re

SCHEMA = 1
CORPORA = {"public-synthetic", "external-private"}
SPLITS = {"dev", "holdout"}
REPORT_STATUSES = {"pass", "fail", "incomplete", "error"}
FINDING_STATUSES = {"pass", "fail", "unknown", "out_of_scope", "not_applicable"}
RULE_KINDS = {"price_limit", "required_material", "conditional_material",
              "unsupported_check"}
MEDIA_KINDS = {"text", "scan-image", "mixed"}
EVIDENCE_SIDES = {"rfp", "bid"}
TRIPLET_ROLES = {"broken", "repaired", "restored"}
CASE_KINDS = {"standard", "deliberate-omission"}
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")


class ManifestError(ValueError):
    """Raised when a manifest cannot be loaded or frozen."""


def _is_int(value) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def file_sha256(path: pathlib.Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            digest.update(chunk)
    return digest.hexdigest()


def resolve_under(root: pathlib.Path, relative: str) -> pathlib.Path:
    """Resolve ``relative`` under ``root`` and refuse escapes."""
    root = root.resolve()
    candidate = (root / relative).resolve()
    if candidate != root and root not in candidate.parents:
        raise ManifestError(f"path escapes corpus root: {relative!r}")
    return candidate


def _check_relative(errors: list[str], ctx: str, value) -> None:
    if not isinstance(value, str) or not value.strip():
        errors.append(f"{ctx}: path must be a non-empty relative string")
    elif pathlib.PurePosixPath(value).is_absolute() or pathlib.PureWindowsPath(value).is_absolute():
        errors.append(f"{ctx}: path must be relative, got {value!r}")
    elif ".." in pathlib.PurePosixPath(value).parts:
        errors.append(f"{ctx}: path must not contain '..', got {value!r}")


def _check_sha(errors: list[str], ctx: str, value) -> None:
    if value is None:
        return
    if not isinstance(value, str) or not _SHA256_RE.match(value):
        errors.append(f"{ctx}: sha256 must be 64 lowercase hex chars or null")


def _validate_document(errors: list[str], ctx: str, doc) -> None:
    if not isinstance(doc, dict):
        errors.append(f"{ctx}: document must be an object")
        return
    _check_relative(errors, ctx, doc.get("path"))
    _check_sha(errors, ctx, doc.get("sha256"))
    if not _is_int(doc.get("pages")) or doc.get("pages", 0) < 1:
        errors.append(f"{ctx}: pages must be a positive integer")
    if doc.get("media") not in MEDIA_KINDS:
        errors.append(f"{ctx}: media must be one of {sorted(MEDIA_KINDS)}")
    if not isinstance(doc.get("doc_type"), str) or not doc.get("doc_type", "").strip():
        errors.append(f"{ctx}: doc_type must be a non-empty string")


def _validate_documents(errors: list[str], ctx: str, docs) -> None:
    if not isinstance(docs, dict):
        errors.append(f"{ctx}: documents must be an object")
        return
    _validate_document(errors, f"{ctx}.rfp", docs.get("rfp"))
    _validate_document(errors, f"{ctx}.bid", docs.get("bid"))
    addenda = docs.get("addenda", [])
    if not isinstance(addenda, list):
        errors.append(f"{ctx}.addenda: must be a list")
        return
    for i, doc in enumerate(addenda):
        _validate_document(errors, f"{ctx}.addenda[{i}]", doc)


def _validate_fake(errors: list[str], ctx: str, case: dict) -> None:
    fake_model = case.get("fake_model")
    mutation = case.get("fake_mutation")
    if fake_model is not None and mutation is not None:
        errors.append(f"{ctx}: set only one of fake_model and fake_mutation")
    if fake_model is not None:
        _check_relative(errors, f"{ctx}.fake_model", fake_model)
        _check_sha(errors, f"{ctx}.fake_model", case.get("fake_sha256"))
    if mutation is not None:
        if not isinstance(mutation, dict):
            errors.append(f"{ctx}.fake_mutation: must be an object")
            return
        _check_relative(errors, f"{ctx}.fake_mutation.base", mutation.get("base"))
        _check_sha(errors, f"{ctx}.fake_mutation", mutation.get("sha256"))
        for key in ("omit_rule_ids", "omit_fact_ids"):
            ids = mutation.get(key, [])
            if not isinstance(ids, list) or not all(isinstance(x, str) and x for x in ids):
                errors.append(f"{ctx}.fake_mutation.{key}: must be a list of strings")


def _validate_finding(errors: list[str], ctx: str, finding) -> None:
    if not isinstance(finding, dict):
        errors.append(f"{ctx}: finding must be an object")
        return
    if not isinstance(finding.get("semantic_key"), str) or not finding.get("semantic_key", "").strip():
        errors.append(f"{ctx}: semantic_key must be a non-empty string")
    rule_id = finding.get("rule_id")
    if rule_id is not None and (not isinstance(rule_id, str) or not rule_id.strip()):
        errors.append(f"{ctx}: rule_id must be a non-empty string or null")
    if finding.get("kind") is not None and finding.get("kind") not in RULE_KINDS:
        errors.append(f"{ctx}: kind must be one of {sorted(RULE_KINDS)} or null")
    if finding.get("expected_status") not in FINDING_STATUSES:
        errors.append(f"{ctx}: expected_status must be one of {sorted(FINDING_STATUSES)}")
    if not isinstance(finding.get("mandatory"), bool):
        errors.append(f"{ctx}: mandatory must be true or false")
    if not isinstance(finding.get("fatal", False), bool):
        errors.append(f"{ctx}: fatal must be true or false")
    reasons = finding.get("expected_reasons", [])
    if not isinstance(reasons, list) or not all(isinstance(x, str) for x in reasons):
        errors.append(f"{ctx}: expected_reasons must be a list of strings")
    pages = finding.get("expected_pages", {})
    if not isinstance(pages, dict) or any(k not in EVIDENCE_SIDES for k in pages):
        errors.append(f"{ctx}: expected_pages keys must be within {sorted(EVIDENCE_SIDES)}")
    elif any(not _is_int(v) or v < 1 for v in pages.values()):
        errors.append(f"{ctx}: expected_pages values must be positive integers")
    evidence = finding.get("expected_evidence", [])
    if not isinstance(evidence, list):
        errors.append(f"{ctx}: expected_evidence must be a list")
        return
    for i, item in enumerate(evidence):
        ictx = f"{ctx}.expected_evidence[{i}]"
        if not isinstance(item, dict):
            errors.append(f"{ictx}: must be an object")
            continue
        if item.get("side") not in EVIDENCE_SIDES:
            errors.append(f"{ictx}: side must be one of {sorted(EVIDENCE_SIDES)}")
        if not _is_int(item.get("page")) or item.get("page", 0) < 1:
            errors.append(f"{ictx}: page must be a positive integer (physical page)")
        if not isinstance(item.get("quote"), str) or not item.get("quote", "").strip():
            errors.append(f"{ictx}: quote must be a non-empty string")
        disposition = item.get("expected_disposition", "accepted")
        if disposition not in ("accepted", "rejected"):
            errors.append(
                f"{ictx}: expected_disposition must be 'accepted' or 'rejected'")
        for key in ("expected_rejected_reason", "expected_rejected_owner_id"):
            value = item.get(key)
            if value is not None and (not isinstance(value, str) or not value.strip()):
                errors.append(f"{ictx}: {key} must be a non-empty string")


def validate_manifest(data) -> list[str]:
    """Return structural errors. An empty list means the shape is valid."""
    errors: list[str] = []
    if not isinstance(data, dict):
        return ["manifest: top level must be an object"]
    if data.get("schema") != SCHEMA:
        errors.append(f"manifest: schema must be {SCHEMA}")
    if data.get("corpus") not in CORPORA:
        errors.append(f"manifest: corpus must be one of {sorted(CORPORA)}")
    if not isinstance(data.get("manifest_id"), str) or not data.get("manifest_id", "").strip():
        errors.append("manifest: manifest_id must be a non-empty string")
    cases = data.get("cases")
    if not isinstance(cases, list) or not cases:
        errors.append("manifest: cases must be a non-empty list")
        return errors

    seen_case_ids: set[str] = set()
    project_split: dict[str, str] = {}
    triplet_roles: dict[str, set[str]] = {}
    for idx, case in enumerate(cases):
        ctx = f"cases[{idx}]"
        if not isinstance(case, dict):
            errors.append(f"{ctx}: case must be an object")
            continue
        case_id = case.get("case_id")
        if not isinstance(case_id, str) or not case_id.strip():
            errors.append(f"{ctx}: case_id must be a non-empty string")
        elif case_id in seen_case_ids:
            errors.append(f"{ctx}: duplicate case_id {case_id!r}")
        else:
            seen_case_ids.add(case_id)
            ctx = f"case {case_id!r}"
        project_id = case.get("project_id")
        if not isinstance(project_id, str) or not project_id.strip():
            errors.append(f"{ctx}: project_id must be a non-empty string")
        if not isinstance(case.get("project_version"), str) or not case.get("project_version", "").strip():
            errors.append(f"{ctx}: project_version must be a non-empty string")
        split = case.get("split")
        if split not in SPLITS:
            errors.append(f"{ctx}: split must be one of {sorted(SPLITS)}")
        elif isinstance(project_id, str) and project_id in project_split:
            if project_split[project_id] != split:
                errors.append(
                    f"{ctx}: project split is per project, not per case; "
                    f"{project_id!r} already uses {project_split[project_id]!r}")
        elif isinstance(project_id, str):
            project_split[project_id] = split
        if case.get("case_kind", "standard") not in CASE_KINDS:
            errors.append(f"{ctx}: case_kind must be one of {sorted(CASE_KINDS)}")
        _validate_documents(errors, f"{ctx}.documents", case.get("documents"))
        _validate_fake(errors, ctx, case)
        if case.get("expected_status") not in REPORT_STATUSES:
            errors.append(f"{ctx}: expected_status must be one of {sorted(REPORT_STATUSES)}")
        findings = case.get("expected_findings", [])
        if not isinstance(findings, list):
            errors.append(f"{ctx}: expected_findings must be a list")
        else:
            keys: set[str] = set()
            for fidx, finding in enumerate(findings):
                _validate_finding(errors, f"{ctx}.expected_findings[{fidx}]", finding)
                if isinstance(finding, dict) and isinstance(finding.get("semantic_key"), str):
                    if finding["semantic_key"] in keys:
                        errors.append(
                            f"{ctx}: duplicate semantic_key {finding['semantic_key']!r}")
                    keys.add(finding["semantic_key"])
        triplet = case.get("repair_triplet")
        if triplet is not None:
            if not isinstance(triplet, dict) or triplet.get("role") not in TRIPLET_ROLES:
                errors.append(f"{ctx}: repair_triplet.role must be one of {sorted(TRIPLET_ROLES)}")
            elif not isinstance(triplet.get("triplet_id"), str) or not triplet.get("triplet_id", "").strip():
                errors.append(f"{ctx}: repair_triplet.triplet_id must be a non-empty string")
            else:
                roles = triplet_roles.setdefault(triplet["triplet_id"], set())
                if triplet["role"] in roles:
                    errors.append(
                        f"{ctx}: triplet {triplet['triplet_id']!r} repeats role "
                        f"{triplet['role']!r}")
                roles.add(triplet["role"])
    return errors


def load_manifest(path: pathlib.Path) -> dict:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ManifestError(f"cannot load manifest {path}: {exc}") from exc
    errors = validate_manifest(data)
    if errors:
        raise ManifestError("invalid manifest:\n" + "\n".join(f"- {e}" for e in errors))
    return data


def canonical_sha256(payload) -> str:
    text = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def manifest_sha256(data: dict) -> str:
    """Hash of the manifest document itself, independent of file layout."""
    return canonical_sha256(data)


def _document_hashes(case: dict, corpus_root: pathlib.Path) -> dict:
    docs = case["documents"]
    entries = {"rfp": docs["rfp"], "bid": docs["bid"]}
    for i, doc in enumerate(docs.get("addenda", [])):
        entries[f"addendum{i + 1}"] = doc
    out = {}
    errors = []
    for key, doc in entries.items():
        path = resolve_under(corpus_root, doc["path"])
        if not path.is_file():
            errors.append(f"case {case.get('case_id')!r}: missing file {doc['path']}")
            continue
        actual = file_sha256(path)
        if doc.get("sha256") is not None and doc["sha256"] != actual:
            errors.append(
                f"case {case.get('case_id')!r}: sha256 mismatch for {doc['path']} "
                f"(manifest declares {doc['sha256']}, file hashes to {actual})")
        out[key] = {"path": doc["path"], "sha256": actual}
    fake = case.get("fake_model")
    if fake is not None:
        path = resolve_under(corpus_root, fake)
        if not path.is_file():
            errors.append(f"case {case.get('case_id')!r}: missing fake model file {fake}")
        else:
            actual = file_sha256(path)
            out["fake_model"] = {"path": fake, "sha256": actual}
            declared = case.get("fake_sha256")
            if declared is not None and declared != actual:
                errors.append(
                    f"case {case.get('case_id')!r}: fake_sha256 mismatch for {fake}")
    mutation = case.get("fake_mutation")
    if mutation is not None:
        path = resolve_under(corpus_root, mutation["base"])
        if not path.is_file():
            errors.append(f"case {case.get('case_id')!r}: missing fake base {mutation['base']}")
        else:
            actual = file_sha256(path)
            if mutation.get("sha256") is not None and mutation["sha256"] != actual:
                errors.append(
                    f"case {case.get('case_id')!r}: fake_mutation sha256 mismatch "
                    f"for {mutation['base']}")
            out["fake_mutation"] = {
                "base": mutation["base"],
                "sha256": actual,
                "omit_rule_ids": mutation.get("omit_rule_ids", []),
                "omit_fact_ids": mutation.get("omit_fact_ids", []),
            }
    if errors:
        raise ManifestError("manifest freeze check failed:\n" + "\n".join(f"- {e}" for e in errors))
    return out


def freeze_corpus(manifest: dict, corpus_root: pathlib.Path) -> dict:
    """Verify declared hashes and return the frozen corpus description.

    The corpus hash covers case ids, document paths and their actual
    file hashes, plus fake-model inputs. Changing one byte of any input
    PDF or fake file changes the corpus hash. Declared hashes that do
    not match the files on disk are an error, never silently replaced.
    """
    root = corpus_root.resolve()
    cases = []
    unfrozen = 0
    for case in manifest["cases"]:
        hashes = _document_hashes(case, root)
        cases.append({"case_id": case["case_id"], "files": hashes})
        for doc in ([case["documents"]["rfp"], case["documents"]["bid"]]
                    + list(case["documents"].get("addenda", []))):
            if doc.get("sha256") is None:
                unfrozen += 1
    payload = {
        "manifest_id": manifest["manifest_id"],
        "corpus": manifest["corpus"],
        "cases": sorted(cases, key=lambda c: c["case_id"]),
    }
    return {
        "manifest_sha256": manifest_sha256(manifest),
        "corpus_hash": canonical_sha256(payload),
        "cases": cases,
        "unfrozen_documents": unfrozen,
    }


def _physical_page_count(path: pathlib.Path) -> int:
    import pypdfium2 as pdfium

    doc = pdfium.PdfDocument(str(path))
    try:
        return len(doc)
    finally:
        doc.close()


def freeze_only(manifest: dict, corpus_root: pathlib.Path) -> dict:
    """Validate structure and fingerprint a manifest. No provider call.

    Structure comes from ``validate_manifest``. Files are checked
    physically: existence, declared ``sha256`` against the file on
    disk, and declared ``pages`` against the physical PDF page count.
    Returns the ``freeze_corpus`` fingerprint plus the number of
    documents whose physical page count was verified. Raises
    ``ManifestError`` listing every physical mismatch found.
    """
    errors = validate_manifest(manifest)
    if errors:
        raise ManifestError("invalid manifest:\n" + "\n".join(f"- {e}" for e in errors))
    frozen = freeze_corpus(manifest, corpus_root)
    root = corpus_root.resolve()
    page_errors: list[str] = []
    verified = 0
    for case in manifest["cases"]:
        docs = [case["documents"]["rfp"], case["documents"]["bid"]]
        docs += list(case["documents"].get("addenda", []))
        for doc in docs:
            path = resolve_under(root, doc["path"])
            if path.suffix.lower() != ".pdf":
                page_errors.append(
                    f"case {case.get('case_id')!r}: cannot verify physical "
                    f"pages for non-PDF document {doc['path']}")
                continue
            try:
                actual = _physical_page_count(path)
            except Exception as exc:
                page_errors.append(
                    f"case {case.get('case_id')!r}: cannot read PDF "
                    f"{doc['path']}: {exc}")
                continue
            verified += 1
            if actual != doc["pages"]:
                page_errors.append(
                    f"case {case.get('case_id')!r}: declared pages "
                    f"{doc['pages']} != physical pages {actual} "
                    f"for {doc['path']}")
    if page_errors:
        raise ManifestError(
            "manifest freeze-only check failed:\n"
            + "\n".join(f"- {e}" for e in page_errors))
    return {
        **frozen,
        "documents_verified": verified,
        "physical_pages_verified": verified,
    }


def select_cases(manifest: dict, split: str = "all",
                 case_ids: list[str] | None = None) -> list[dict]:
    cases = list(manifest["cases"])
    if split != "all":
        cases = [c for c in cases if c["split"] == split]
    if case_ids:
        wanted = set(case_ids)
        cases = [c for c in cases if c["case_id"] in wanted]
    return cases


def split_summary(manifest: dict) -> dict:
    """Project-level split view. A project appears under exactly one split."""
    summary: dict[str, list[str]] = {"dev": [], "holdout": []}
    for case in manifest["cases"]:
        bucket = summary.setdefault(case["split"], [])
        if case["project_id"] not in bucket:
            bucket.append(case["project_id"])
    return summary
