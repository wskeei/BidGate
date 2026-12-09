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

Runnable forms, from the repository root:

```bash
python3 -m tests.evals.eval_runner --manifest tests/evals/manifest.public.json
python3 tests/evals/eval_runner.py --manifest tests/evals/manifest.public.json --repeat 2 --out /tmp/results.json
```

Exit codes: 0 every selected case scored exactly as expected,
1 score mismatches (including a deliberate-omission case the current
engine clears), 2 harness or run errors.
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
}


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
        "mode_kind": "fake-offline" if mode == "fake" else "live-single-model",
        "returncode": returncode,
        "elapsed_s": elapsed,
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
    parser.add_argument("--mode", choices=["fake", "live"], default="fake",
                        help="fake (offline, default) or live (explicit, one model)")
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
        frozen = eval_manifest.freeze_corpus(manifest, corpus_root)
        cases = eval_manifest.select_cases(manifest, args.split, args.case_id or None)
        if not cases:
            raise UsageError("no cases selected; check --split and --case-id")
        if args.repeat < 1:
            raise UsageError("--repeat must be at least 1")
        if args.mode == "live":
            check_live_env(os.environ)
        else:
            for case in cases:
                if not case.get("fake_model") and not case.get("fake_mutation"):
                    raise UsageError(
                        f"case {case['case_id']!r} has no fake input; "
                        "fake mode cannot run it (live mode does not need one)")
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
                    record = run_one(case, corpus_root, repo_root, args.mode,
                                     run_index, workdir, timeout=args.timeout)
                except (UsageError, eval_manifest.ManifestError, OSError) as exc:
                    print(f"eval_runner: {exc}", file=sys.stderr)
                    return 2
                records.append(record)
                print(_summary_line(record))

    totals = eval_scoring.aggregate([r["score"] for r in records])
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
        "mode_kind": "fake-offline" if args.mode == "fake" else "live-single-model",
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
        "triplets": triplet_results,
        "runs": records,
    }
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
        "triplets_ok": all(t["ok"] for t in triplet_results),
        "triplets": len(triplet_results),
    }, ensure_ascii=False))
    if totals["run_errors"]:
        return 2
    mismatched = (
        totals["false_clearance"] or totals["false_block"]
        or totals["rules_missed"] or totals["unknown"]
        or totals["bad_citations"] or totals["fatal_exact_mismatches"]
        or totals["overall_mismatches"]
        or any(not t["ok"] for t in triplet_results)
    )
    return 1 if mismatched else 0


if __name__ == "__main__":
    sys.exit(main())
