"""Evaluation runner. Drives the public CLI only, through subprocess.

Offline fake mode is the default. It sets ``BIDGATE_MODEL_MODE=fake``
and points the engine at a canned response file, so no provider is
contacted and no credential is needed. Fake-mode numbers measure the
harness, the scorer and deterministic engine behaviour on synthetic
inputs. They are not a real-model score, and every result file says
so in ``metric_scope``.

Live mode is explicit (``--mode live``). It never falls back to a
second model inside this harness. The engine keeps its single
configured model. Before any subprocess starts, live mode checks that
``BIDGATE_MODEL_NAME`` and ``BIDGATE_MODEL_API_KEY`` are set in the
environment. Missing values stop the run with exit code 2. The key is
never read into a result file and never passed as a CLI argument.

Harness mode (``--mode harness --reports-dir DIR``) is the primary
workflow and needs no API key. An external harness session (Codex or
OpenCode) saves one BidGate report JSON per case per repeat at
``DIR/<case_id>/run-<run_index>.json`` (``run_index`` is 0-based).
Each saved file carries labels at the top level: ``mode`` equal to
``harness``, ``case_id``, ``run_index`` and ``source_sha256`` with
the sha256 of the exact rfp, bid and addenda files. The runner
rejects a file whose labels are missing, whose mode is not
``harness``, or whose source hashes do not match the files frozen
from the manifest (a stale report). Accepted reports go through the
same scorer as fake and live reports. This runner makes no provider
call in harness mode.

``--freeze-only`` validates the manifest structure and fingerprints
the corpus files (existence, declared hashes, physical page counts)
and exits without any provider call or CLI run.

Runnable forms, from the repository root:

```bash
python3 -m tests.evals.eval_runner --manifest tests/evals/manifest.public.json
python3 tests/evals/eval_runner.py --manifest tests/evals/manifest.public.json --repeat 2 --out /tmp/results.json
python3 -m tests.evals.eval_runner --manifest tests/evals/manifest.public.json --freeze-only
python3 -m tests.evals.eval_runner --manifest tests/evals/manifest.public.json --mode harness --reports-dir /tmp/bidgate-reports --repeat 2
```

Exit codes: 0 every selected enforceable case scored exactly as
expected, 1 score mismatches in enforceable cases, 2 harness or run
errors (including a stale or mismatched harness report). Cases with
``case_kind`` ``deliberate-omission`` are a diagnostic canary: they
are scored and reported under ``diagnostic_totals`` and never set
the exit code on their own.
"""
from __future__ import annotations

import argparse
import json
import os
import pathlib
import subprocess
import sys
import tempfile
import time

try:  # package import: python -m tests.evals.eval_runner, pytest
    from . import eval_manifest, eval_scoring
except ImportError:  # direct script: python tests/evals/eval_runner.py
    sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))
    from evals import eval_manifest, eval_scoring

MODEL_ENV_KEYS = (
    "BIDGATE_MODEL_MODE",
    "BIDGATE_MODEL_NAME",
    "BIDGATE_MODEL_API_KEY",
    "BIDGATE_MODEL_BASE_URL",
    "BIDGATE_PAGES_PER_REQUEST",
    "BIDGATE_FAKE_MODEL_FILE",
)
METRIC_SCOPES = {
    "fake": ("offline fake responses; results measure harness, scorer and "
             "deterministic engine behaviour, not a real model"),
    "live": "single configured live model; model name comes from each report",
    "harness": ("reports saved by an external harness session and scored "
                "locally; this runner made no provider call"),
}
MODE_KINDS = {"fake": "fake-offline", "live": "live-single-model",
              "harness": "harness"}


def mode_kind(mode: str) -> str:
    return MODE_KINDS[mode]


class UsageError(RuntimeError):
    pass


def find_repo_root(start: pathlib.Path) -> pathlib.Path:
    here = start.resolve()
    for candidate in (here, *here.parents):
        if (candidate / "src" / "bidgate" / "cli.py").is_file():
            return candidate
    raise UsageError(
        f"cannot find repository root (src/bidgate/cli.py) from {start}; "
        "pass --repo-root")


def materialize_fake(case: dict, corpus_root: pathlib.Path,
                     workdir: pathlib.Path) -> pathlib.Path:
    """Return the fake-model file for one case under ``workdir``."""
    if case.get("fake_model"):
        return eval_manifest.resolve_under(corpus_root, case["fake_model"])
    mutation = case.get("fake_mutation")
    if mutation:
        base = eval_manifest.resolve_under(corpus_root, mutation["base"])
        try:
            data = json.loads(base.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise UsageError(f"cannot read fake base {base}: {exc}") from exc

        def omit(items, ids):
            return [x for x in items if not (isinstance(x, dict) and x.get("id") in ids)]

        drop_rules = set(mutation.get("omit_rule_ids", []))
        drop_facts = set(mutation.get("omit_fact_ids", []))
        for section in data.values():
            if isinstance(section, dict):
                if drop_rules and isinstance(section.get("rules"), list):
                    section["rules"] = omit(section["rules"], drop_rules)
                if drop_facts and isinstance(section.get("facts"), list):
                    section["facts"] = omit(section["facts"], drop_facts)
        path = workdir / f"fake-{case['case_id']}.json"
        path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
        return path
    raise UsageError(
        f"case {case.get('case_id')!r} has no fake model input; "
        "fake mode needs fake_model or fake_mutation")


def check_live_env(env: dict) -> None:
    missing = [key for key in ("BIDGATE_MODEL_NAME", "BIDGATE_MODEL_API_KEY")
               if not (env.get(key) or "").strip()]
    if missing:
        raise UsageError(
            "live mode needs these environment variables set locally: "
            + ", ".join(missing)
            + " (no provider call was made; fake mode needs no credential)")


def build_env(mode: str, fake_file: pathlib.Path | None, repo_root: pathlib.Path,
              base_env: dict | None = None) -> dict:
    env = dict(os.environ if base_env is None else base_env)
    if mode == "fake":
        for key in MODEL_ENV_KEYS:
            env.pop(key, None)
        env["BIDGATE_MODEL_MODE"] = "fake"
        env["BIDGATE_FAKE_MODEL_FILE"] = str(fake_file)
    else:
        # Live mode keeps the operator's model configuration untouched.
        # Only the fake seam is removed.
        env.pop("BIDGATE_FAKE_MODEL_FILE", None)
        env["BIDGATE_MODEL_MODE"] = "live"
    src = str(repo_root / "src")
    existing = env.get("PYTHONPATH", "")
    env["PYTHONPATH"] = src + (os.pathsep + existing if existing else "")
    return env


def document_path(corpus_root: pathlib.Path, doc: dict) -> pathlib.Path:
    return eval_manifest.resolve_under(corpus_root, doc["path"])


def run_one(case: dict, corpus_root: pathlib.Path, repo_root: pathlib.Path,
            mode: str, run_index: int, workdir: pathlib.Path,
            timeout: int = 120) -> dict:
    fake_file = materialize_fake(case, corpus_root, workdir) if mode == "fake" else None
    env = build_env(mode, fake_file, repo_root)
    docs = case["documents"]
    cmd = [sys.executable, "-m", "bidgate.cli", "check",
           "--rfp", str(document_path(corpus_root, docs["rfp"])),
           "--bid", str(document_path(corpus_root, docs["bid"]))]
    for doc in docs.get("addenda", []):
        cmd += ["--addendum", str(document_path(corpus_root, doc))]
    cmd.append("--json")
    started = time.monotonic()
    error = None
    report = None
    returncode = None
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, env=env,
                              timeout=timeout, cwd=str(repo_root))
        returncode = proc.returncode
        try:
            report = json.loads(proc.stdout)
        except json.JSONDecodeError:
            error = (f"CLI emitted no JSON report (rc={returncode}); "
                     f"stderr tail: {proc.stderr[-2000:]!r} "
                     f"stdout tail: {proc.stdout[-500:]!r}")
    except (subprocess.TimeoutExpired, OSError) as exc:
        error = f"CLI run failed: {exc}"
    elapsed = round(time.monotonic() - started, 3)
    score = eval_scoring.score_case(case, report)
    if error and not isinstance(report, dict):
        score["run_error_detail"] = error
    model = report.get("model") if isinstance(report, dict) else None
    model_info = {}
    if isinstance(model, dict):
        model_info = {"mode": model.get("mode"), "model": model.get("model")}
    return {
        "case_id": case["case_id"],
        "run_index": run_index,
        "mode_kind": mode_kind(mode),
        "report_file": None,
        "returncode": returncode,
        "elapsed_s": elapsed,
        "run_error": score.get("run_error_detail"),
        "report_model": model_info,
        "report_status": score["actual_status"],
        "report": report,
        "score": score,
    }


def harness_report_path(reports_dir: pathlib.Path, case_id: str,
                        run_index: int) -> pathlib.Path:
    return reports_dir / case_id / f"run-{run_index}.json"


def expected_source_sha256(frozen: dict, case_id: str) -> dict:
    """Actual per-file hashes from the frozen corpus for one case."""
    for entry in frozen.get("cases", []):
        if entry.get("case_id") != case_id:
            continue
        files = entry.get("files", {})
        addendum_keys = sorted(
            (k for k in files if k.startswith("addendum")),
            key=lambda k: int(k.removeprefix("addendum") or 0))
        return {
            "rfp": files.get("rfp", {}).get("sha256"),
            "bid": files.get("bid", {}).get("sha256"),
            "addenda": [files[k].get("sha256") for k in addendum_keys],
        }
    raise UsageError(f"frozen corpus has no entry for case {case_id!r}")


def load_harness_report(path: pathlib.Path, case: dict, run_index: int,
                        expected_sha: dict) -> tuple[dict | None, str | None]:
    """Load one saved harness report and validate its labels.

    Returns ``(report, None)`` on success or ``(None, error)`` when the
    file is missing, unparsable, mislabelled, or stale. A stale report
    (label hashes differ from the frozen corpus files) is rejected
    whole, never scored.
    """
    if not path.is_file():
        return None, (
            f"missing harness report {path}; harness mode needs one saved "
            f"report per case per repeat at <reports-dir>/<case_id>/"
            f"run-<run_index>.json")
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        return None, f"harness report {path} is not valid JSON: {exc}"
    if not isinstance(data, dict):
        return None, f"harness report {path}: top level must be an object"
    if data.get("mode") != "harness":
        return None, (
            f"harness report {path}: mode label must be 'harness', "
            f"got {data.get('mode')!r}")
    if data.get("case_id") != case.get("case_id"):
        return None, (
            f"harness report {path}: case_id label "
            f"{data.get('case_id')!r} != expected {case.get('case_id')!r}")
    label_run = data.get("run_index")
    if label_run != run_index or isinstance(label_run, bool):
        return None, (
            f"harness report {path}: run_index label {label_run!r} "
            f"!= expected {run_index!r}")
    labels = data.get("source_sha256")
    if not isinstance(labels, dict):
        return None, (
            f"harness report {path}: source_sha256 label must be an object "
            "with rfp, bid and addenda hashes")
    for side in ("rfp", "bid"):
        if labels.get(side) != expected_sha.get(side):
            return None, (
                f"harness report {path}: source_sha256.{side} label "
                f"{labels.get(side)!r} != corpus file hash "
                f"{expected_sha.get(side)!r} (stale or mismatched report)")
    label_addenda = labels.get("addenda", [])
    expected_addenda = expected_sha.get("addenda", [])
    if not isinstance(label_addenda, list) \
            or list(label_addenda) != list(expected_addenda):
        return None, (
            f"harness report {path}: source_sha256.addenda label "
            f"{label_addenda!r} != corpus file hashes "
            f"{expected_addenda!r} (stale or mismatched report)")
    report = data
    if isinstance(data.get("report"), dict) and "findings" not in data:
        report = data["report"]
    return report, None


def run_one_harness(case: dict, reports_dir: pathlib.Path, run_index: int,
                    expected_sha: dict) -> dict:
    """Score one saved harness report. No subprocess, no provider call."""
    path = harness_report_path(reports_dir, case["case_id"], run_index)
    started = time.monotonic()
    report, error = load_harness_report(path, case, run_index, expected_sha)
    if error is None and (not isinstance(report, dict)
                          or not isinstance(report.get("findings"), list)
                          or "status" not in report):
        error = (f"harness report {path} has no usable status/findings; "
                 "the saved BidGate report JSON was rejected")
        report = None
    score = eval_scoring.score_case(case, report)
    if error:
        score["run_error_detail"] = error
    model = report.get("model") if isinstance(report, dict) else None
    model_info = {}
    if isinstance(model, dict):
        model_info = {"mode": model.get("mode"), "model": model.get("model")}
    return {
        "case_id": case["case_id"],
        "run_index": run_index,
        "mode_kind": mode_kind("harness"),
        "report_file": str(path),
        "returncode": None,
        "elapsed_s": round(time.monotonic() - started, 3),
        "run_error": score.get("run_error_detail"),
        "report_model": model_info,
        "report_status": score["actual_status"],
        "report": report,
        "score": score,
    }


def _summary_line(record: dict) -> str:
    counts = record["score"]["counts"]
    flags = ",".join(f"{k}={v}" for k, v in counts.items() if v) or "clean"
    return (f"{record['case_id']} run{record['run_index']} "
            f"status={record['report_status']} {flags}")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="eval_runner",
        description="Run BidGate evaluation cases through the public CLI.")
    parser.add_argument("--manifest", required=True, help="manifest JSON path")
    parser.add_argument("--corpus-root", default=None,
                        help="directory that manifest-relative paths resolve under; "
                             "required for external-private manifests")
    parser.add_argument("--repo-root", default=None,
                        help="checkout root with src/bidgate; default: found from cwd")
    parser.add_argument("--mode", choices=["fake", "live", "harness"],
                        default="fake",
                        help="fake (offline, default), live (explicit, one "
                             "model) or harness (score saved reports, no "
                             "provider call)")
    parser.add_argument("--reports-dir", default=None,
                        help="directory holding saved harness reports at "
                             "<case_id>/run-<run_index>.json; required with "
                             "--mode harness")
    parser.add_argument("--freeze-only", action="store_true",
                        help="validate the manifest and fingerprint the "
                             "corpus files physically, then exit; no "
                             "provider call and no CLI run")
    parser.add_argument("--repeat", type=int, default=1,
                        help="runs per case; every run is kept (default 1)")
    parser.add_argument("--split", choices=["dev", "holdout", "all"], default="all")
    parser.add_argument("--case-id", action="append", default=[],
                        help="run only this case_id; repeatable")
    parser.add_argument("--out", default=None,
                        help="write the full results JSON here; keep private runs "
                             "outside the checkout")
    parser.add_argument("--timeout", type=int, default=120)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        repo_root = (pathlib.Path(args.repo_root).resolve() if args.repo_root
                     else find_repo_root(pathlib.Path.cwd()))
        manifest_path = pathlib.Path(args.manifest)
        if not manifest_path.is_absolute():
            manifest_path = repo_root / manifest_path
        manifest = eval_manifest.load_manifest(manifest_path)
        if args.corpus_root:
            corpus_root = pathlib.Path(args.corpus_root).resolve()
        elif manifest["corpus"] == "public-synthetic":
            corpus_root = repo_root
        else:
            raise UsageError(
                "external-private manifest needs --corpus-root (the local "
                "directory outside the checkout that holds the labelled files)")
        if args.freeze_only:
            frozen = eval_manifest.freeze_only(manifest, corpus_root)
            freeze_result = {
                "schema": 1,
                "mode": "freeze-only",
                "manifest_id": manifest["manifest_id"],
                "corpus": manifest["corpus"],
                "manifest_sha256": frozen["manifest_sha256"],
                "corpus_hash": frozen["corpus_hash"],
                "unfrozen_documents": frozen["unfrozen_documents"],
                "split_summary": eval_manifest.split_summary(manifest),
                "cases": frozen["cases"],
                "case_count": len(frozen["cases"]),
                "documents_verified": frozen["documents_verified"],
                "physical_pages_verified": frozen["physical_pages_verified"],
            }
            if args.out:
                out_path = pathlib.Path(args.out)
                out_path.parent.mkdir(parents=True, exist_ok=True)
                out_path.write_text(
                    json.dumps(freeze_result, ensure_ascii=False, indent=2),
                    encoding="utf-8")
                print(f"wrote {out_path} (cases={freeze_result['case_count']})")
            print(json.dumps({
                "mode_kind": "freeze-only",
                "manifest_sha256": frozen["manifest_sha256"],
                "corpus_hash": frozen["corpus_hash"],
                "unfrozen_documents": frozen["unfrozen_documents"],
                "documents_verified": frozen["documents_verified"],
                "cases": freeze_result["case_count"],
            }, ensure_ascii=False))
            return 0
        frozen = eval_manifest.freeze_corpus(manifest, corpus_root)
        cases = eval_manifest.select_cases(manifest, args.split, args.case_id or None)
        if not cases:
            raise UsageError("no cases selected; check --split and --case-id")
        if args.repeat < 1:
            raise UsageError("--repeat must be at least 1")
        reports_dir = None
        if args.mode == "harness":
            if not args.reports_dir:
                raise UsageError(
                    "--mode harness needs --reports-dir DIR holding one saved "
                    "report per case per repeat at "
                    "<case_id>/run-<run_index>.json")
            reports_dir = pathlib.Path(args.reports_dir).resolve()
        elif args.reports_dir:
            raise UsageError("--reports-dir only applies to --mode harness")
        if args.mode == "live":
            check_live_env(os.environ)
        elif args.mode == "fake":
            for case in cases:
                if not case.get("fake_model") and not case.get("fake_mutation"):
                    raise UsageError(
                        f"case {case['case_id']!r} has no fake input; "
                        "fake mode cannot run it (live mode does not need one, "
                        "harness mode reads saved reports instead)")
    except (eval_manifest.ManifestError, UsageError, OSError) as exc:
        print(f"eval_runner: {exc}", file=sys.stderr)
        return 2

    case_by_id = {c["case_id"]: c for c in cases}
    records: list[dict] = []
    with tempfile.TemporaryDirectory(prefix="bidgate-eval-") as tmp:
        workdir = pathlib.Path(tmp)
        for case in cases:
            for run_index in range(args.repeat):
                try:
                    if args.mode == "harness":
                        record = run_one_harness(
                            case, reports_dir, run_index,
                            expected_source_sha256(frozen, case["case_id"]))
                    else:
                        record = run_one(case, corpus_root, repo_root, args.mode,
                                         run_index, workdir, timeout=args.timeout)
                except (UsageError, eval_manifest.ManifestError, OSError) as exc:
                    print(f"eval_runner: {exc}", file=sys.stderr)
                    return 2
                records.append(record)
                print(_summary_line(record))

    totals = eval_scoring.aggregate([r["score"] for r in records])
    enforceable = [
        r for r in records
        if case_by_id[r["case_id"]].get("case_kind", "standard")
        != "deliberate-omission"]
    diagnostic = [
        r for r in records
        if case_by_id[r["case_id"]].get("case_kind", "standard")
        == "deliberate-omission"]
    enforceable_totals = eval_scoring.aggregate([r["score"] for r in enforceable])
    diagnostic_totals = eval_scoring.aggregate([r["score"] for r in diagnostic])
    triplet_results = []
    for run_index in range(args.repeat):
        group = [{"case": case_by_id[cid], "score": record["score"]}
                 for record in records if record["run_index"] == run_index
                 for cid in [record["case_id"]]
                 if (case_by_id[cid].get("repair_triplet") or {}).get("triplet_id")]
        # Group by triplet_id, then evaluate each complete triplet.
        by_triplet: dict[str, list[dict]] = {}
        for item in group:
            tid = item["case"]["repair_triplet"]["triplet_id"]
            by_triplet.setdefault(tid, []).append(item)
        for items in by_triplet.values():
            roles = {item["case"]["repair_triplet"]["role"] for item in items}
            if roles == {"broken", "repaired", "restored"}:
                triplet_results.append(
                    eval_scoring.evaluate_triplet(items, run_index))

    results = {
        "schema": 1,
        "mode": args.mode,
        "mode_kind": mode_kind(args.mode),
        "metric_scope": METRIC_SCOPES[args.mode],
        "manifest_id": manifest["manifest_id"],
        "corpus": manifest["corpus"],
        "manifest_sha256": frozen["manifest_sha256"],
        "corpus_hash": frozen["corpus_hash"],
        "unfrozen_documents": frozen["unfrozen_documents"],
        "split_filter": args.split,
        "split_summary": eval_manifest.split_summary(manifest),
        "repeat": args.repeat,
        "totals": totals,
        "enforceable_totals": enforceable_totals,
        "diagnostic_totals": diagnostic_totals,
        "triplets": triplet_results,
        "runs": records,
    }
    if args.mode == "harness":
        results["reports_dir"] = str(reports_dir)
    if args.out:
        out_path = pathlib.Path(args.out)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(
            json.dumps(results, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"wrote {out_path} (runs={totals['runs']})")
    print(json.dumps({
        "mode_kind": results["mode_kind"],
        "metric_scope": results["metric_scope"],
        "corpus_hash": results["corpus_hash"],
        "totals": totals,
        "enforceable_totals": enforceable_totals,
        "diagnostic_totals": diagnostic_totals,
        "triplets_ok": all(t["ok"] for t in triplet_results),
        "triplets": len(triplet_results),
    }, ensure_ascii=False))
    # The deliberate-omission canary is diagnostic only. It never sets
    # the exit code on its own; enforceable cases decide the gate.
    if enforceable_totals["run_errors"]:
        return 2
    mismatched = (
        enforceable_totals["false_clearance"] or enforceable_totals["false_block"]
        or enforceable_totals["overall_false_clearance"]
        or enforceable_totals["overall_false_block"]
        or enforceable_totals["rules_missed"] or enforceable_totals["unknown"]
        or enforceable_totals["bad_citations"]
        or enforceable_totals["fatal_exact_mismatches"]
        or enforceable_totals["overall_mismatches"]
        or any(not t["ok"] for t in triplet_results)
    )
    return 1 if mismatched else 0


if __name__ == "__main__":
    sys.exit(main())
