"""Public CLI contract regressions on committed synthetic PDFs.

Assertions stay on the observable JSON report (status, finding status,
cited pages) and deliberately avoid internal reason codes.
"""
from __future__ import annotations

import copy
import json
import os
import pathlib
import subprocess
import sys

import pytest

ROOT = pathlib.Path(__file__).resolve().parents[1]
FIXTURES = ROOT / "tests" / "fixtures"
RFP = FIXTURES / "rfp.pdf"
SRC = ROOT / "src"


def _over_limit_payload() -> dict:
    return json.loads(
        (FIXTURES / "fake_responses" / "over_limit.json").read_text(encoding="utf-8"))


def _bid_price(payload: dict) -> dict:
    return next(f for f in payload["bid"]["facts"] if f["id"] == "bid_price")


def _run_cli(tmp_path: pathlib.Path, payload: dict,
             bid_name: str = "bid_over_limit.pdf") -> tuple[subprocess.CompletedProcess, dict]:
    fake_file = tmp_path / "fake_model.json"
    fake_file.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    env = dict(os.environ)
    env["BIDGATE_MODEL_MODE"] = "fake"
    env["BIDGATE_FAKE_MODEL_FILE"] = str(fake_file)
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


def test_amount_disagreeing_with_cited_evidence_cannot_pass(tmp_path):
    payload = copy.deepcopy(_over_limit_payload())
    # Only the structured amount changes; the cited evidence still reads
    # "投标总价：120000元/年" on bid page 2, above the 100000 limit.
    _bid_price(payload)["amount"] = "90000"

    proc, report = _run_cli(tmp_path, payload)

    assert proc.returncode != 0
    assert report["status"] != "pass"
    price = _finding(report, "price_limit")
    assert price["status"] != "pass"
    grounded_pages = {e["page"] for e in price["bid_evidence"]}
    rejected_pages = {
        r["page"] for r in report["rejected_evidence"] if r["owner_id"] == "bid_price"}
    assert 2 in grounded_pages | rejected_pages, (
        f"expected grounded or rejected bid_price evidence on page 2, "
        f"got price={price} rejected={report['rejected_evidence']}")


@pytest.mark.parametrize(
    "amount,unit,currency",
    [
        ("NaN", "元/年", "CNY"),
        ("90000", "美元/年", "CNY"),
    ],
    ids=["non-finite-amount", "unsupported-unit-with-cny-currency"],
)
def test_malformed_price_never_passes_or_crashes(tmp_path, amount, unit, currency):
    payload = copy.deepcopy(_over_limit_payload())
    fact = _bid_price(payload)
    fact["amount"] = amount
    fact["unit"] = unit
    fact["currency"] = currency

    proc, report = _run_cli(tmp_path, payload)

    assert proc.returncode != 0
    assert report["status"] != "pass"
    assert _finding(report, "price_limit")["status"] != "pass"


def test_bid_payload_cannot_supply_functional_rfp_rule(tmp_path):
    payload = copy.deepcopy(_over_limit_payload())
    # A bid-side rule reusing the RFP rule id with an inflated limit.
    payload["bid"]["rules"] = [{
        "id": "price_limit",
        "kind": "price_limit",
        "mandatory": True,
        "description": "最高限价10万元/年，超限无效",
        "amount": "100",
        "unit": "万元/年",
        "currency": "CNY",
        "material_key": None,
        "exception_key": None,
        "condition_key": None,
        "evidence": [{"role": "rfp", "page": 2, "snippet": "最高限价：10万元/年"}],
    }]

    proc, report = _run_cli(tmp_path, payload)

    assert proc.returncode != 0
    assert report["status"] != "pass"
    price = _finding(report, "price_limit")
    assert price["status"] != "pass"
    assert price["details"].get("limit_base_amount") != "1000000"
