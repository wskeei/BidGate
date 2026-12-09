"""Public CLI: bidgate check --rfp PATH --bid PATH [--addendum PATH...] [--json]"""
from __future__ import annotations

import argparse
import json
import pathlib
import sys

from .engine import run_check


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
    check.add_argument("--json", action="store_true",
                       help="emit one structured JSON report only")
    return parser


def _print_human(report: dict) -> None:
    print(f"status: {report['status']}")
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


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if args.command != "check":  # pragma: no cover - argparse enforces this
        return 2
    report, exit_code = run_check(
        pathlib.Path(args.rfp),
        pathlib.Path(args.bid),
        [pathlib.Path(p) for p in args.addendum],
    )
    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        _print_human(report)
    return exit_code


if __name__ == "__main__":
    sys.exit(main())
