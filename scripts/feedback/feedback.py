#!/usr/bin/env python3
"""Capture confirmed BidGate feedback and prepare an isolated fix worktree.

Standard library only. This script reads the feedback record the operator
names, the synthetic files that record names under tests/fixtures/, and local
git objects. It makes no network or model call. It runs no push or merge.
Creating a worktree happens only when the operator passes --execute.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import re
import shlex
import subprocess
import sys
from pathlib import Path, PurePosixPath

SCHEMA_VERSION = 1
MODEL_RUNNER = "opencode run --model 'opencode/muse-ember-1.1-free#max' '<this prompt>'"
_TOP_KEYS = {
    "schema_version", "id", "kind", "status", "summary", "case",
    "expected", "observed", "known_bad_revision", "verification",
}
_CASE_KEYS = {"rfp", "bid", "spec"}
_CASE_SUFFIXES = {"rfp": ".pdf", "bid": ".pdf", "spec": ".json"}
_CHECK_KEYS = {"rule_id", "status", "reasons", "pages"}
_ROLES = {"rfp", "bid"}

_ID_RE = re.compile(r"^[a-z][a-z0-9-]*[a-z0-9]$")
_RULE_RE = re.compile(r"^[a-z][a-z0-9_]*$")
_REASON_RE = re.compile(r"^[a-z][a-z0-9_]*$")
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_REVISION_RE = re.compile(r"^[0-9a-f]{40}$")
_PATH_TOKEN_RE = re.compile(
    r"^tests/[A-Za-z0-9_.\-/]+(?:::[A-Za-z0-9_]+)?$")
_SUMMARY_BANNED = (
    re.compile(r"(?:^|[\s\"'(])/(?:home|tmp|Users|var|etc|private|root)/"),
    re.compile(r"[A-Za-z]:\\"),
    re.compile(r"\.\./"),
    re.compile(r"https?://", re.IGNORECASE),
    re.compile(r"[^@\s]+@[^@\s]+\.[^@\s]+"),
    re.compile(r"api[_-]?key|password|passwd|secret|bearer\s|sk-[A-Za-z0-9]",
               re.IGNORECASE),
)
_SUMMARY_QUOTES = {'"', "“", "”", "‘", "’", "`"}


class FeedbackError(ValueError):
    pass


def _is_int(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _exact_keys(obj: dict, expected: set[str], ctx: str,
                errors: list[str]) -> None:
    keys = set(obj)
    for key in sorted(expected - keys):
        errors.append(f"{ctx}: missing field {key!r}")
    for key in sorted(keys - expected):
        errors.append(f"{ctx}: unexpected field {key!r}")


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(65536), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _normalise_case_path_errors(raw: object, ctx: str,
                                errors: list[str]) -> str | None:
    if not isinstance(raw, str) or not raw:
        errors.append(f"{ctx}: path must be a non-empty string")
        return None
    if "\\" in raw or raw.startswith("/") or " " in raw:
        errors.append(f"{ctx}: path must be a repo-relative POSIX path with no spaces")
        return None
    parts = PurePosixPath(raw).parts
    cleaned = [part for part in parts if part not in (".", "")]
    if not cleaned or any(part == ".." for part in cleaned):
        errors.append(f"{ctx}: path must stay inside the repository")
        return None
    if cleaned[0] != "tests" or (len(cleaned) < 2 or cleaned[1] != "fixtures"):
        errors.append(f"{ctx}: path must be under tests/fixtures/")
        return None
    return "/".join(cleaned)


def _resolve_case_file(repo_root: Path, rel_path: str, suffix: str,
                       ctx: str, errors: list[str]) -> Path | None:
    if not rel_path.endswith(suffix):
        errors.append(f"{ctx}: path must end with {suffix}")
        return None
    path = (repo_root / rel_path).resolve()
    try:
        path.relative_to(repo_root.resolve())
    except ValueError:
        errors.append(f"{ctx}: path resolves outside the repository")
        return None
    if not path.is_file():
        errors.append(f"{ctx}: file does not exist: {rel_path}")
        return None
    return path


def _git_ok(repo_root: Path, *args: str) -> bool:
    try:
        proc = subprocess.run(
            ["git", "-C", str(repo_root), *args],
            capture_output=True, text=True, timeout=60, check=False)
    except (OSError, subprocess.TimeoutExpired):
        return False
    return proc.returncode == 0


def _git_text(repo_root: Path, *args: str) -> str | None:
    try:
        proc = subprocess.run(
            ["git", "-C", str(repo_root), *args],
            capture_output=True, text=True, timeout=60, check=False)
    except (OSError, subprocess.TimeoutExpired):
        return None
    if proc.returncode != 0:
        return None
    return proc.stdout.strip()


def _check_summary(value: object, errors: list[str]) -> None:
    if not isinstance(value, str):
        errors.append("summary: must be a string")
        return
    if value != value.strip() or not 10 <= len(value) <= 160:
        errors.append("summary: must be 10 to 160 characters with no outer spaces")
    if any(ord(char) < 32 for char in value):
        errors.append("summary: must not contain control characters")
    if any(char in _SUMMARY_QUOTES for char in value):
        errors.append("summary: must not contain quoted text")
    for pattern in _SUMMARY_BANNED:
        if pattern.search(value):
            errors.append("summary: must not contain paths, addresses, or secrets")
            return


def _check_reasons(value: object, status: object, ctx: str,
                   errors: list[str]) -> None:
    if not isinstance(value, list):
        errors.append(f"{ctx}.reasons: must be a list")
        return
    seen: set[str] = set()
    for item in value:
        if not isinstance(item, str) or not _REASON_RE.match(item):
            errors.append(f"{ctx}.reasons: each reason must match [a-z][a-z0-9_]*")
            return
        if item in seen:
            errors.append(f"{ctx}.reasons: reasons must be unique")
            return
        seen.add(item)
    if status == "pass" and value:
        errors.append(f"{ctx}.reasons: a pass check must have no reasons")
    if status == "fail" and not value:
        errors.append(f"{ctx}.reasons: a fail check must name at least one reason")


def _check_pages(value: object, ctx: str, errors: list[str],
                 require_non_empty: bool) -> None:
    if not isinstance(value, dict):
        errors.append(f"{ctx}.pages: must be an object keyed by rfp or bid")
        return
    if require_non_empty and not value:
        errors.append(f"{ctx}.pages: name at least one expected page")
    for role, pages in value.items():
        if role not in _ROLES:
            errors.append(f"{ctx}.pages: unknown role {role!r}")
            continue
        if not isinstance(pages, list) or not pages:
            errors.append(f"{ctx}.pages.{role}: must be a non-empty list of pages")
            continue
        if any(not _is_int(page) or page < 1 for page in pages):
            errors.append(f"{ctx}.pages.{role}: pages must be positive integers")
            continue
        if pages != sorted(set(pages)):
            errors.append(f"{ctx}.pages.{role}: pages must be unique and ascending")


def _check_one_side(value: object, ctx: str, errors: list[str],
                    require_pages: bool) -> dict | None:
    if not isinstance(value, dict):
        errors.append(f"{ctx}: must be an object")
        return None
    _exact_keys(value, _CHECK_KEYS, ctx, errors)
    rule_id = value.get("rule_id")
    if not isinstance(rule_id, str) or not _RULE_RE.match(rule_id):
        errors.append(f"{ctx}.rule_id: must match [a-z][a-z0-9_]*")
    if value.get("status") not in ("pass", "fail"):
        errors.append(f"{ctx}.status: must be pass or fail")
    _check_reasons(value.get("reasons"), value.get("status"), ctx, errors)
    _check_pages(value.get("pages"), ctx, errors, require_pages)
    return value


def _check_command(value: object, errors: list[str]) -> None:
    ctx = "verification.command"
    if not isinstance(value, list) or not all(isinstance(t, str) for t in value):
        errors.append(f"{ctx}: must be a list of strings")
        return
    if value[:4] != ["uv", "run", "--locked", "pytest"]:
        errors.append(f"{ctx}: must start with uv run --locked pytest")
        return
    has_test_path = False
    for token in value[4:]:
        if token == "-q":
            continue
        if _PATH_TOKEN_RE.match(token) and ".." not in token.split("/"):
            has_test_path = True
            continue
        errors.append(f"{ctx}: unsafe or unsupported argument {token!r}")
        return
    if not has_test_path:
        errors.append(f"{ctx}: must name at least one tests/ path")


def _check_case(value: object, repo_root: Path | None,
                errors: list[str]) -> None:
    if not isinstance(value, dict):
        errors.append("case: must be an object")
        return
    _exact_keys(value, _CASE_KEYS, "case", errors)
    for key in sorted(_CASE_KEYS):
        entry = value.get(key)
        ctx = f"case.{key}"
        if not isinstance(entry, dict):
            if key in value:
                errors.append(f"{ctx}: must be an object")
            continue
        _exact_keys(entry, {"path", "sha256"}, ctx, errors)
        rel_path = _normalise_case_path_errors(entry.get("path"), f"{ctx}.path",
                                               errors)
        if rel_path is not None and entry.get("path") != rel_path:
            errors.append(f"{ctx}.path: must be in normalised form {rel_path!r}")
            rel_path = None
        digest = entry.get("sha256")
        if not isinstance(digest, str) or not _SHA256_RE.match(digest):
            errors.append(f"{ctx}.sha256: must be 64 lowercase hex characters")
            digest = None
        if repo_root is not None and rel_path is not None:
            path = _resolve_case_file(repo_root, rel_path, _CASE_SUFFIXES[key],
                                      ctx, errors)
            if path is not None and digest is not None:
                if _sha256_file(path) != digest:
                    errors.append(f"{ctx}.sha256: does not match {rel_path}")


def validate_record(data: object, repo_root: Path | None = None) -> list[str]:
    """Return validation errors for one feedback record. Empty means valid."""
    errors: list[str] = []
    if not isinstance(data, dict):
        return ["record: must be a JSON object"]
    _exact_keys(data, _TOP_KEYS, "record", errors)
    if data.get("schema_version") != SCHEMA_VERSION or isinstance(
            data.get("schema_version"), bool):
        errors.append(f"schema_version: must be {SCHEMA_VERSION}")
    record_id = data.get("id")
    if (not isinstance(record_id, str) or not 3 <= len(record_id) <= 64
            or not _ID_RE.match(record_id)):
        errors.append("id: must be 3 to 64 chars matching [a-z][a-z0-9-]*[a-z0-9]")
    kind = data.get("kind")
    if kind not in ("miss", "false_alarm"):
        errors.append("kind: must be miss or false_alarm")
    if data.get("status") != "confirmed":
        errors.append("status: must be confirmed")
    _check_summary(data.get("summary"), errors)
    _check_case(data.get("case"), repo_root, errors)
    expected = _check_one_side(data.get("expected"), "expected", errors, True)
    observed = _check_one_side(data.get("observed"), "observed", errors, False)
    if expected is not None and observed is not None:
        if expected.get("rule_id") != observed.get("rule_id"):
            errors.append("expected.rule_id and observed.rule_id must match")
        pair = (observed.get("status"), expected.get("status"))
        if kind == "miss" and pair != ("pass", "fail"):
            errors.append("kind miss: observed must be pass and expected must be fail")
        if kind == "false_alarm" and pair != ("fail", "pass"):
            errors.append(
                "kind false_alarm: observed must be fail and expected must be pass")
    revision = data.get("known_bad_revision")
    if not isinstance(revision, str) or not _REVISION_RE.match(revision) \
            or revision == "0" * 40:
        errors.append("known_bad_revision: must be a full 40 character commit id")
    elif repo_root is not None:
        resolved = _git_text(repo_root, "rev-parse", "--verify",
                             f"{revision}^{{commit}}")
        if resolved != revision:
            errors.append("known_bad_revision: commit is not in this repository")
    verification = data.get("verification")
    if not isinstance(verification, dict):
        errors.append("verification: must be an object")
    else:
        _exact_keys(verification, {"command"}, "verification", errors)
        _check_command(verification.get("command"), errors)
    return errors


def load_record(path: Path) -> dict:
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise FeedbackError(f"cannot read record {path}: {exc}") from exc
    try:
        data = json.loads(text)
    except json.JSONDecodeError as exc:
        raise FeedbackError(f"record {path} is not valid JSON: {exc}") from exc
    if not isinstance(data, dict):
        raise FeedbackError(f"record {path}: must be a JSON object")
    return data


def build_prompt(record: dict, repo_root: str, worktree: str, branch: str) -> str:
    case = record["case"]
    expected = record["expected"]
    observed = record["observed"]
    command = shlex.join(record["verification"]["command"])
    lines = [
        f"Read {worktree}/pstack/skills/poteto-mode/worker.md before anything else.",
        "",
        f"Goal: fix confirmed feedback {record['id']} ({record['kind']}) "
        "in an isolated worktree.",
        "",
        f"Repository: {repo_root}",
        f"Worktree: {worktree}",
        f"Branch: {branch}",
        f"Base (known bad revision): {record['known_bad_revision']}",
        f"Summary: {record['summary']}",
        "",
        "Synthetic case:",
    ]
    for key in ("rfp", "bid", "spec"):
        lines.append(f"- {key}: {case[key]['path']} sha256={case[key]['sha256']}")
    lines += [
        "",
        f"Expected: rule {expected['rule_id']} status {expected['status']} "
        f"reasons {expected['reasons']} pages {expected['pages']}",
        f"Observed at base: rule {observed['rule_id']} status {observed['status']} "
        f"reasons {observed['reasons']} pages {observed['pages']}",
        f"Verification command: {command}",
        "",
        "Read these files in this worktree before editing:",
        "- AGENTS.md",
        "- docs/maintainer-workflow.md",
        "- docs/feedback.md",
        "- pstack/skills/poteto-mode/SKILL.md",
        "- pstack/skills/poteto-mode/playbooks/bug-fix.md",
        "- pstack/skills/poteto-mode/playbooks/feature.md",
        "- pstack/skills/architect/SKILL.md",
        "- pstack/skills/principle-sequence-verifiable-units/SKILL.md",
        "- pstack/skills/technical-writing/SKILL.md",
        "- pstack/skills/unslop/SKILL.md",
        "",
        "Rules:",
        "- Use synthetic tracked files only. Do not read real tender PDFs "
        "or any private corpus.",
        "- Do not put private names, private file names, or quoted private "
        "text in tracked files.",
        "- Add or update a regression test under tests/ that shows the "
        "expected result. The test must fail at the base revision for the "
        "stated reason.",
        "- Make the smallest fix the evidence justifies. "
        "Do not change unrelated files.",
        f"- Run {command}, then uv run --locked pytest -q, and Ruff on "
        "changed Python files.",
        "- Commit the reviewed files in this worktree. State what changed "
        "in the commit message.",
        "- Do not push. Do not merge. Do not call remote providers other "
        "than OpenCode itself.",
        "",
        f"Run this prompt from the repository root with: {MODEL_RUNNER}",
        "",
    ]
    return "\n".join(lines)


def _cmd_hash(args: argparse.Namespace) -> int:
    repo_root = Path(args.repo).resolve()
    if not repo_root.is_dir():
        raise FeedbackError(f"repository directory does not exist: {repo_root}")
    case: dict[str, dict[str, str]] = {}
    for key, raw in (("rfp", args.rfp), ("bid", args.bid), ("spec", args.spec)):
        errors: list[str] = []
        rel_path = _normalise_case_path_errors(raw, key, errors)
        if rel_path is None:
            raise FeedbackError("; ".join(errors))
        path = _resolve_case_file(repo_root, rel_path, _CASE_SUFFIXES[key],
                                  key, errors)
        if path is None:
            raise FeedbackError("; ".join(errors))
        case[key] = {"path": rel_path, "sha256": _sha256_file(path)}
    print(json.dumps({"case": case}, indent=2, ensure_ascii=False))
    return 0


def _cmd_validate(args: argparse.Namespace) -> int:
    repo_root = Path(args.repo).resolve()
    if not repo_root.is_dir():
        raise FeedbackError(f"repository directory does not exist: {repo_root}")
    record = load_record(Path(args.record))
    errors = validate_record(record, repo_root)
    if errors:
        for error in errors:
            print(f"error: {error}", file=sys.stderr)
        return 2
    print(f"valid: {record['id']} ({record['kind']}, {record['status']})")
    return 0


def _cmd_prepare(args: argparse.Namespace) -> int:
    repo_root = Path(args.repo).resolve()
    worktrees_dir = Path(args.worktrees_dir).resolve()
    if not repo_root.is_dir():
        raise FeedbackError(f"repository directory does not exist: {repo_root}")
    if not worktrees_dir.is_dir():
        raise FeedbackError(
            f"worktrees directory does not exist: {worktrees_dir}")
    record = load_record(Path(args.record))
    errors = validate_record(record, repo_root)
    if errors:
        for error in errors:
            print(f"error: {error}", file=sys.stderr)
        return 2
    dest = worktrees_dir / record["id"]
    branch = f"bidgate/feedback-{record['id']}"
    try:
        dest.resolve().relative_to(repo_root)
    except ValueError:
        pass
    else:
        raise FeedbackError("worktree path must be outside the repository")
    if dest.exists() or dest.is_symlink():
        raise FeedbackError(f"worktree path already exists: {dest}")
    if _git_ok(repo_root, "show-ref", "--verify", "--quiet",
               f"refs/heads/{branch}"):
        raise FeedbackError(f"branch already exists: {branch}")
    prompt_path = Path(args.prompt_out) if args.prompt_out else None
    if prompt_path is not None and (prompt_path.exists()
                                    or prompt_path.is_symlink()):
        raise FeedbackError(f"prompt file already exists: {prompt_path}")
    base = record["known_bad_revision"]
    git_command = (f"git -C {repo_root} worktree add -b {branch} {dest} {base}")
    created = False
    if args.execute:
        proc = subprocess.run(
            ["git", "-C", str(repo_root), "worktree", "add", "-b", branch,
             str(dest), base],
            capture_output=True, text=True, timeout=120, check=False)
        if proc.returncode != 0:
            raise FeedbackError(
                f"git worktree add failed: {proc.stderr.strip() or proc.stdout.strip()}")
        created = True
        if _git_text(dest, "branch", "--show-current") != branch:
            raise FeedbackError("new worktree is not on the expected branch")
        if _git_text(dest, "rev-parse", "HEAD") != base:
            raise FeedbackError("new worktree is not at the known bad revision")
    prompt = build_prompt(record, str(repo_root), str(dest), branch)
    print(f"worktree: {dest}")
    print(f"branch: {branch}")
    print(f"base: {base}")
    print(f"git command: {git_command}")
    print(f"created: {'yes' if created else 'no'}")
    print("--- OpenCode prompt ---")
    print(prompt, end="")
    print("--- end OpenCode prompt ---")
    if prompt_path is not None:
        prompt_path.parent.mkdir(parents=True, exist_ok=True)
        prompt_path.write_text(prompt, encoding="utf-8")
        print(f"prompt file: {prompt_path}")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Validate confirmed feedback and prepare an isolated worktree.")
    sub = parser.add_subparsers(dest="command", required=True)

    p_hash = sub.add_parser("hash", help="print case paths and sha256 values")
    p_hash.add_argument("--repo", default=".")
    p_hash.add_argument("--rfp", required=True)
    p_hash.add_argument("--bid", required=True)
    p_hash.add_argument("--spec", required=True)
    p_hash.set_defaults(func=_cmd_hash)

    p_validate = sub.add_parser("validate", help="validate one feedback record")
    p_validate.add_argument("record")
    p_validate.add_argument("--repo", default=".")
    p_validate.set_defaults(func=_cmd_validate)

    p_prepare = sub.add_parser(
        "prepare", help="print the worktree plan, or create it with --execute")
    p_prepare.add_argument("record")
    p_prepare.add_argument("--repo", default=".")
    p_prepare.add_argument("--worktrees-dir", required=True)
    p_prepare.add_argument("--execute", action="store_true",
                           help="create the worktree and branch now")
    p_prepare.add_argument("--prompt-out", default=None,
                           help="also write the OpenCode prompt to this path")
    p_prepare.set_defaults(func=_cmd_prepare)

    args = parser.parse_args(argv)
    try:
        return int(args.func(args))
    except FeedbackError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
