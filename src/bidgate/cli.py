"""Public CLI.

Stable check form::

    bidgate check --rfp PATH --bid PATH [--addendum PATH...]
                  [--attachment PATH...] [--report-dir DIR] [--json]

Saved runs use one explicit syntax::

    bidgate report show RUN_ID [--report-dir DIR] [--json]
    bidgate report verify [RUN_ID] [--report-dir DIR] [--json]

``show`` requires a RUN_ID and verifies the saved report against the
current source files before presenting it: a stale/invalid report is
reported as diagnostics (exit 2), never presented as a current verdict.
``verify`` without a RUN_ID verifies the latest saved run.

The check report is always emitted on stdout exactly as before (JSON
with ``--json``); persistence to the report directory is silent.
"""
from __future__ import annotations

import argparse
import json
import pathlib
import sys

from .engine import run_check
from .reports import DEFAULT_REPORT_DIR, compute_fingerprint, file_sha256, make_run_id
from .reports import latest_report, load_report, validate_saved_report, verify_report
from .scope import unknown_scope


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="bidgate",
        description="PDF-first bid checker (detected facts only; never green on unknown).")
    sub = parser.add_subparsers(dest="command", required=True)
    check = sub.add_parser("check", help="check a bid PDF against an RFP PDF")
    check.add_argument("--rfp", required=True, help="tender/RFP PDF (physical pages)")
    check.add_argument("--bid", required=True, help="bid/proposal PDF")
    check.add_argument("--addendum", action="append", default=[],
                       help="addendum PDF; repeatable, processed after the RFP")
    check.add_argument("--attachment", action="append", default=[],
                       help="referenced attachment PDF; repeatable, processed "
                            "after addenda as an RFP-side rule source")
    check.add_argument("--report-dir", default=str(DEFAULT_REPORT_DIR),
                       help="directory for saved run reports (default: .bidgate/runs)")
    check.add_argument("--confirmations-file",
                       help="optional JSON file with lot/version confirmations")
    check.add_argument("--json", action="store_true",
                       help="emit one structured JSON report only")

    report = sub.add_parser("report",
                            help="show or verify a saved run report")
    report.add_argument("action", choices=["show", "verify"],
                        help="show RUN_ID, or verify [RUN_ID] (default: latest)")
    report.add_argument("run_id", nargs="?",
                        help="RUN_ID (required for show; verify defaults to latest)")
    report.add_argument("--report-dir", default=str(DEFAULT_REPORT_DIR),
                        help="directory holding saved run reports (default: .bidgate/runs)")
    report.add_argument("--json", action="store_true",
                        help="emit one structured JSON object only")
    return parser


def _print_human(report: dict) -> None:
    print(f"status: {report['status']}")
    if report.get("run_id"):
        print(f"run_id: {report['run_id']}")
    if report.get("fingerprint"):
        print(f"fingerprint: {report['fingerprint']}")
    scope = report.get("scope") or {}
    if scope:
        print(f"scope: {scope.get('category')} complete={scope.get('complete')} "
              f"reasons={','.join(scope.get('reasons') or []) or '-'}")
    if report.get("report_path"):
        print(f"report_path: {report['report_path']}")
    print(report["disclaimer"])
    for item in report.get("errors", []):
        print(f"error: {item['path']}: {item['reason']}")
    for finding in report["findings"]:
        reasons = ",".join(finding["reasons"]) or "-"
        print(f"{finding['rule_id']}: {finding['status']} "
              f"(mandatory={finding['mandatory']}) reasons={reasons}")
    cov = report["coverage"]
    print(f"coverage: rules={cov['rules_extracted']} facts={cov['facts_extracted']} "
          f"rejected_evidence={cov['evidence_rejected']} "
          f"model_failures={len(cov['model_failures'])} reasons={cov['reasons']}")


def _load_confirmations(path_text: str):
    path = pathlib.Path(path_text)
    if not path.is_file():
        raise ValueError(f"confirmations file not found: {path}")
    with open(path, encoding="utf-8") as fh:
        data = json.load(fh)
    if not isinstance(data, (dict, list)):
        raise ValueError("confirmations file must contain a JSON object or array")
    return data


def _confirmations_error_report(args, reason: str) -> dict:
    scope = unknown_scope("input_validation_failed")
    specs = [(args.rfp, "rfp", "rfp")]
    specs += [(p, "rfp", f"addendum{i}") for i, p in enumerate(args.addendum, 1)]
    specs += [(p, "rfp", f"attachment{i}") for i, p in enumerate(args.attachment, 1)]
    specs.append((args.bid, "bid", "bid"))
    sources = []
    for raw, role, label in specs:
        absolute = str(pathlib.Path(raw).resolve())
        sources.append({
            "id": label, "label": label, "role": role,
            "kind": "tender" if label == "rfp" else label.rstrip("0123456789"),
            "path": absolute, "file": pathlib.Path(raw).name,
            "sha256": file_sha256(absolute), "size": None, "pages": 0,
        })
    model = {"mode": "none", "model": None, "base_url": None}
    fingerprint = compute_fingerprint(
        [{"id": s["id"], "role": s["role"], "sha256": s["sha256"], "pages": 0}
         for s in sources], model)
    coverage = {
        "documents": [], "rules_extracted": 0, "facts_extracted": 0,
        "findings": {"pass": 0, "fail": 0, "unknown": 0,
                     "out_of_scope": 0, "not_applicable": 0},
        "evidence_rejected": 0, "model_failures": [],
        "reasons": ["input_validation_failed"], "complete": False,
        "scope": scope,
        "processing": {"documents": [], "pages": [], "extraction": [],
                       "rules_extracted": 0, "facts_extracted": 0,
                       "evidence_rejected": 0, "model_failures": [],
                       "reasons": ["input_validation_failed"]},
    }
    return {
        "schema_version": 1,
        "run_id": make_run_id(),
        "fingerprint": fingerprint,
        "status": "error",
        "disclaimer": "MVP report over detected facts only. It is not a "
                      "legal-validity opinion and does not claim all tender "
                      "rules are covered.",
        "inputs": {
            "rfp": sources[0]["path"],
            "bid": sources[-1]["path"],
            "addenda": args.addendum,
            "attachments": args.attachment,
            "sources": sources,
        },
        "model": model,
        "confirmations": None,
        "findings": [],
        "rejected_evidence": [],
        "errors": [{"path": str(args.confirmations_file), "reason": reason}],
        "coverage": coverage,
        "processing": coverage["processing"],
        "scope": scope,
    }


def _latest_run_id(report_dir: str) -> str | None:
    path = latest_report(report_dir)
    return path.stem if path is not None else None


def _print_diagnostics(diagnostics: dict, json_mode: bool) -> None:
    if json_mode:
        print(json.dumps(diagnostics, ensure_ascii=False, indent=2))
    else:
        print(f"valid: {diagnostics.get('valid')}")
        print(f"status: {diagnostics.get('status')}")
        print(f"run_id: {diagnostics.get('run_id')}")
        print(f"reasons: {','.join(diagnostics.get('reasons') or []) or '-'}")
        if diagnostics.get("path"):
            print(f"path: {diagnostics['path']}")


def _not_found_diagnostics() -> dict:
    return {"valid": False, "stale": False, "status": "not_found",
            "reasons": ["report_not_found"], "run_id": None,
            "fingerprint": None, "expected_fingerprint": None,
            "current_fingerprint": None, "sources": []}


def _run_report(args) -> int:
    mode = args.action
    run_id = args.run_id
    report_dir = args.report_dir
    if mode == "verify":
        target = run_id or _latest_run_id(report_dir)
        diagnostics = (_not_found_diagnostics() if target is None
                       else validate_saved_report(report_dir, target))
        _print_diagnostics(diagnostics, args.json)
        return 0 if diagnostics.get("valid") else 2

    # show: a RUN_ID is required, and the saved report is verified
    # against the current source files before it is presented. A
    # stale/invalid report yields diagnostics only, never the old
    # verdict as if it were current.
    if not run_id:
        diagnostics = {**_not_found_diagnostics(), "status": "invalid",
                       "reasons": ["missing_run_id"]}
        _print_diagnostics(diagnostics, args.json)
        return 2
    try:
        report = load_report(report_dir, run_id)
    except Exception as exc:
        diagnostics = validate_saved_report(report_dir, run_id)
        if diagnostics.get("status") == "ok":
            diagnostics = {**diagnostics, "valid": False, "status": "invalid",
                           "reasons": [f"report_unreadable: {exc}"]}
        _print_diagnostics(diagnostics, args.json)
        if not args.json:
            print(f"error: {exc}", file=sys.stderr)
        return 2
    diagnostics = verify_report(report)
    if not diagnostics.get("valid"):
        saved = validate_saved_report(report_dir, run_id)
        _print_diagnostics(saved, args.json)
        return 2
    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        _print_human(report)
    return 0


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if args.command == "report":
        return _run_report(args)
    if args.command != "check":  # pragma: no cover - argparse enforces this
        return 2

    confirmations = None
    if args.confirmations_file:
        try:
            confirmations = _load_confirmations(args.confirmations_file)
        except Exception as exc:
            report = _confirmations_error_report(
                args, f"invalid_confirmations_file: {exc}")
            if args.json:
                print(json.dumps(report, ensure_ascii=False, indent=2))
            else:
                _print_human(report)
            return 2

    report, exit_code = run_check(
        pathlib.Path(args.rfp),
        pathlib.Path(args.bid),
        [pathlib.Path(p) for p in args.addendum],
        attachments=[pathlib.Path(p) for p in args.attachment],
        confirmations=confirmations,
        report_dir=pathlib.Path(args.report_dir),
    )
    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        _print_human(report)
    return exit_code


if __name__ == "__main__":
    sys.exit(main())
