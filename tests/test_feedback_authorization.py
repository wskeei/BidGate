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

from bidgate.checks import evaluate
from bidgate.models import Fact, Rule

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


def _authorization_finding(snippet: str):
    # Unit level, because no synthetic PDF page holds both statements below.
    rule = Rule(
        id="authorization_required", kind="required_material", mandatory=True,
        material_key="authorization_letter",
        exception_key="legal_representative_participation")
    fact = Fact(
        id="auth_fact", kind="material_presence",
        material_key="authorization_letter", present=True,
        exception_applies=False)
    grounded_rules = {"authorization_required": [{
        "role": "rfp", "file": "rfp.pdf", "page": 4,
        "snippet": "投标文件必须包含授权书扫描件"}]}
    grounded_facts = {"auth_fact": [{
        "role": "bid", "file": "bid_missing_auth.pdf", "page": 3,
        "snippet": snippet}]}
    return evaluate([rule], [fact], grounded_rules, grounded_facts)[0]


def test_unrelated_not_provided_wording_does_not_fail_authorization():
    # Negative control: the not-provided marker belongs to another material.
    finding = _authorization_finding("授权书已提交，社保证明未提供")
    assert finding.status == "pass"
    assert finding.reasons == []


def test_positive_and_negative_authorization_wording_is_unknown():
    finding = _authorization_finding("授权书：已提交，授权书：未提供")
    assert finding.status == "unknown"
    assert finding.reasons == ["ambiguous_material_presence"]


def test_conditional_tender_quote_does_not_override_present_authorization():
    # Tender policy in conditional form is not a status field in this bid.
    finding = _authorization_finding("若未提供授权书，将作废标")
    assert finding.status == "pass"
    assert finding.reasons == []


def test_clean_bid_still_passes():
    proc, report = _run_cli("bid_clean.pdf", "clean")
    assert proc.returncode == 0, proc.stderr
    assert report["status"] == "pass"
    auth = _finding(report, "authorization_required")
    assert auth["status"] == "pass"
    assert auth["rule_evidence"][0]["page"] == 4
    assert auth["bid_evidence"][0]["page"] == 3
