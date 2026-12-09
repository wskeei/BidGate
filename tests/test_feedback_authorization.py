"""Feedback regression: a truncated authorization snippet cannot pass.

The fake model response in ``contradictory_auth.json`` claims the
authorization letter is present and cites only the snippet
``授权书`` on bid page 3. The actual synthetic bid page 3 reads
``授权书：未提供`` (full negative quote), which negates that claim.
The public CLI must therefore fail authorization_required with
``missing_required_material`` instead of passing the whole bid.
"""
from __future__ import annotations

import json
import os
import pathlib
import subprocess
import sys

ROOT = pathlib.Path(__file__).resolve().parents[1]
FIXTURES = ROOT / "tests" / "fixtures"
RFP = FIXTURES / "rfp.pdf"
SRC = ROOT / "src"


def _run_cli(bid_name: str, fake_name: str):
    env = dict(os.environ)
    env["BIDGATE_MODEL_MODE"] = "fake"
    env["BIDGATE_FAKE_MODEL_FILE"] = str(
        FIXTURES / "fake_responses" / f"{fake_name}.json")
    # Prove tests need no credentials.
    env.pop("BIDGATE_MODEL_NAME", None)
    env.pop("BIDGATE_MODEL_API_KEY", None)
    # Run the checked-out src, not any bidgate installed for another tree.
    env["PYTHONPATH"] = str(SRC) + (
        os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else "")
    proc = subprocess.run(
        [sys.executable, "-m", "bidgate.cli", "check",
         "--rfp", str(RFP), "--bid", str(FIXTURES / bid_name), "--json"],
        capture_output=True, text=True, env=env, timeout=120, cwd=ROOT)
    assert "Traceback" not in proc.stderr, proc.stderr
    try:
        report = json.loads(proc.stdout)
    except json.JSONDecodeError as exc:
        raise AssertionError(
            f"CLI did not emit a JSON report: rc={proc.returncode}\n"
            f"stdout={proc.stdout!r}\nstderr={proc.stderr!r}") from exc
    return proc, report


def _finding(report: dict, rule_id: str) -> dict:
    matches = [f for f in report["findings"] if f["rule_id"] == rule_id]
    assert len(matches) == 1, f"expected one finding for {rule_id}, got {matches}"
    return matches[0]


def test_contradictory_authorization_claim_cannot_pass_on_negative_bid():
    proc, report = _run_cli("bid_missing_auth.pdf", "contradictory_auth")
    assert proc.returncode == 1, proc.stderr
    assert report["status"] == "fail"
    auth = _finding(report, "authorization_required")
    assert auth["status"] == "fail"
    assert auth["reasons"] == ["missing_required_material"]
    # Tender page 4 requires the authorization letter.
    assert auth["rule_evidence"][0]["page"] == 4
    # Bid page 3 must be displayed with its full negative quote, not
    # only the truncated substring cited by the fake response.
    assert auth["bid_evidence"][0]["page"] == 3
    assert auth["bid_evidence"][0]["snippet"] == "授权书：未提供"


def test_clean_bid_still_passes():
    proc, report = _run_cli("bid_clean.pdf", "clean")
    assert proc.returncode == 0, proc.stderr
    assert report["status"] == "pass"
    auth = _finding(report, "authorization_required")
    assert auth["status"] == "pass"
    assert auth["rule_evidence"][0]["page"] == 4
    assert auth["bid_evidence"][0]["page"] == 3
