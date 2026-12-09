"""Harness manager tests on tracked synthetic fixtures.

A stub runner stands in for the future engine signature
(run_check(..., extraction_adapter=..., report_dir=..., attachments=...,
confirmations=...)): it calls adapter.extract_document per loaded PdfDoc,
preserves ModelError.partial + chunk_records like the risk contract engine
checklist, derives run_id deterministically from input hashes + adapter
report_config + extracted items, and writes the report into the report_dir
store. It does not fake engine findings.
"""
from __future__ import annotations

import base64
import copy
import hashlib
import json
import pathlib
import shutil
import uuid

import pytest

from bidgate import harness
from bidgate.model import ModelError
from bidgate.pdfdoc import load_pdf
from bidgate.models import parse_extraction

ROOT = pathlib.Path(__file__).resolve().parents[1]
FIXTURES = ROOT / "tests" / "fixtures"
RFP = FIXTURES / "rfp.pdf"
BID = FIXTURES / "bid_clean.pdf"
BID_SCAN = FIXTURES / "bid_scan_unreadable.pdf"


def make_rule(rule_id, kind, page, snippet, role="rfp", **overrides):
    rule = {
        "id": rule_id, "kind": kind, "mandatory": True,
        "description": overrides.pop("description", snippet),
        "amount": None, "unit": None, "currency": None,
        "material_key": None, "exception_key": None, "condition_key": None,
        "evidence": [{"role": role, "page": page, "snippet": snippet}],
    }
    rule.update(overrides)
    return rule


def make_fact(fact_id, kind, page, snippet, role="bid", **overrides):
    fact = {
        "id": fact_id, "kind": kind, "amount": None, "unit": None,
        "currency": None, "material_key": None, "present": None,
        "exception_applies": None, "condition_met": None,
        "evidence": [{"role": role, "page": page, "snippet": snippet}],
    }
    fact.update(overrides)
    return fact


def make_candidate(page=3, candidate_id="cand1", **overrides):
    candidate = {
        "id": candidate_id, "material_key": "authorization_letter",
        "page": page,
        "bbox": {"x0": 0.1, "y0": 0.1, "x1": 0.6, "y1": 0.4},
        "apparent_fields": {
            "document_type": "authorization_letter", "entity_name": None,
            "expiry_date": None, "lot": None, "readable": True,
            "apparent_seal_present": False,
            "apparent_signature_present": False},
    }
    candidate.update(overrides)
    return candidate


RULE_TEMPLATES = [
    (2, make_rule("price_limit", "price_limit", 2, "最高限价：10万元/年",
                  amount="10", unit="万元/年", currency="CNY")),
    (4, make_rule("authorization_required", "required_material", 4,
                  "投标文件必须包含授权书扫描件",
                  material_key="authorization_letter",
                  exception_key="legal_representative_participation")),
    (3, make_rule("subcontract_evidence", "conditional_material", 3,
                  "须提供分包承担主体的资质等级证明",
                  material_key="subcontractor_qualification",
                  condition_key="bid_declares_subcontracting")),
]
FACT_TEMPLATES = [
    (2, make_fact("bid_price", "bid_price", 2, "投标总价：95000元/年",
                  amount="95000", unit="元/年", currency="CNY")),
    (3, make_fact("auth_fact", "material_presence", 3, "授权书",
                  material_key="authorization_letter", present=True,
                  exception_applies=False)),
    (4, make_fact("subcontract_fact", "material_presence", 4,
                  "本投标文件不拟分包",
                  material_key="subcontractor_qualification", present=False,
                  condition_met=False)),
]


def clean_result(task):
    if task["role"] == "rfp":
        rules = [copy.deepcopy(r) for page, r in RULE_TEMPLATES
                 if task["page_start"] <= page <= task["page_end"]]
        return {"rules": rules, "facts": []}
    facts = [copy.deepcopy(f) for page, f in FACT_TEMPLATES
             if task["page_start"] <= page <= task["page_end"]]
    return {"rules": [], "facts": facts}


def empty_result(task):
    return {"rules": [], "facts": []}


def drive(manager, job_id, result_fn=clean_result):
    while True:
        task = manager.next_task(job_id)
        if task["task_id"] is None:
            return task
        manager.submit(job_id, task["task_id"], result_fn(task))


class StubRunner:
    """Future-engine stand-in: adapter in, (report with run_id, exit) out."""

    def __init__(self):
        self.calls = []
        self.extracted = {}

    def __call__(self, rfp, bid, addenda=None, *, extraction_adapter=None,
                 report_dir=None, attachments=None, confirmations=None):
        assert extraction_adapter is not None
        self.calls.append({
            "extraction_adapter": extraction_adapter,
            "report_dir": report_dir, "attachments": attachments,
            "confirmations": confirmations, "addenda": list(addenda or []),
        })
        specs = [(pathlib.Path(rfp), "rfp", "rfp")]
        specs += [(pathlib.Path(p), "rfp", f"addendum{i}")
                  for i, p in enumerate(addenda or [], 1)]
        specs += [(pathlib.Path(p), "rfp", f"attachment{i}")
                  for i, p in enumerate(attachments or [], 1)]
        specs.append((pathlib.Path(bid), "bid", "bid"))
        self.extracted = {}
        incomplete = False
        for path, role, label in specs:
            doc = load_pdf(path, role, label)
            try:
                raw = extraction_adapter.extract_document(doc)
                records = raw["chunk_records"]
                partial = {k: raw[k]
                           for k in ("rules", "facts", "image_candidates")}
            except ModelError as exc:  # future-engine preservation path
                records = list(getattr(exc, "chunk_records", ()))
                partial = getattr(exc, "partial")
                assert partial is not None
            parse_extraction(partial)  # engine boundary ignores extra keys
            incomplete = incomplete or any(
                r["status"] == "failed" for r in records)
            self.extracted[label] = {**partial, "chunk_records": records}
        seed = {
            "config": extraction_adapter.report_config(),
            "inputs": [[label, hashlib.sha256(path.read_bytes()).hexdigest()]
                       for path, _role, label in specs],
            "confirmations": confirmations,
            "extracted": {
                label: {"rules": raw["rules"], "facts": raw["facts"],
                        "image_candidates": raw["image_candidates"]}
                for label, raw in self.extracted.items()},
        }
        run_id = hashlib.sha256(json.dumps(
            seed, sort_keys=True, ensure_ascii=False).encode("utf-8")).hexdigest()
        report = {"run_id": run_id,
                  "status": "incomplete" if incomplete else "pass",
                  "findings": []}
        if report_dir is not None:
            store = pathlib.Path(report_dir)
            store.mkdir(parents=True, exist_ok=True)
            (store / f"{run_id}.json").write_text(
                json.dumps(report, ensure_ascii=False), encoding="utf-8")
        return report, (2 if incomplete else 0)


def make_manager():
    stub = StubRunner()
    return harness.HarnessJobManager(engine_runner=stub), stub


def test_happy_path_hands_free_loop_to_finish(tmp_path):
    manager, stub = make_manager()
    store = tmp_path / "reports"
    summary = manager.begin(RFP, BID, report_dir=store)
    job_id = summary["job_id"]
    assert uuid.UUID(job_id).version == 4
    assert [i["label"] for i in summary["inputs"]] == ["rfp", "bid"]
    assert summary["inputs"][0]["sha256"] == \
        hashlib.sha256(RFP.read_bytes()).hexdigest()
    assert len(summary["task_ids"]) == 2
    assert all(uuid.UUID(t).version == 4 for t in summary["task_ids"])

    first = manager.next_task(job_id)
    assert first["label"] == "rfp" and first["role"] == "rfp"
    assert (first["page_start"], first["page_end"]) == (1, 5)
    assert "untrusted DATA" in first["prompt"] and "role=rfp" in first["prompt"]
    assert "amount" in first["schema"]["properties"]["rules"]["items"]["required"]
    assert "bbox" in json.dumps(first["schema"])
    assert any("最高限价：10万元/年" in p["text"] for p in first["pages"])
    assert first["images"] == []

    drive(manager, job_id)
    assert manager.status(job_id)["status"] == "ready"
    done = manager.next_task(job_id)
    assert done["task_id"] is None and done["done"] is True

    result = manager.finish(job_id)
    assert result["cached"] is False
    assert result["report_id"] == result["run_id"] == result["report"]["run_id"]
    assert result["exit_code"] == 0 and result["status"] == "pass"
    assert len(stub.calls) == 1
    assert stub.calls[0]["report_dir"] == store
    assert (store / f"{result['run_id']}.json").is_file()
    assert {r["id"] for r in stub.extracted["rfp"]["rules"]} == \
        {"price_limit", "authorization_required", "subcontract_evidence"}
    assert stub.extracted["rfp"]["chunk_records"] == [{
        "label": "rfp", "role": "rfp", "page_start": 1, "page_end": 5,
        "status": "success", "rules_count": 3, "facts_count": 0,
        "image_candidates_count": 0, "scan_pages": [],
        "scan_render_failures": [], "reason": None, "reason_code": None}]
    assert manager.status(job_id)["run_id"] == result["run_id"]

    again = manager.finish(job_id)
    assert again["cached"] is True and again["report_id"] == result["report_id"]
    assert len(stub.calls) == 1  # idempotent finalization: runner not re-called


def test_tasks_are_five_pages_with_at_most_one_image_page(monkeypatch):
    manager, stub = make_manager()
    summary = manager.begin(RFP, BID_SCAN)
    job_id = summary["job_id"]
    rfp_task = manager.next_task(job_id)
    assert (rfp_task["page_start"], rfp_task["page_end"]) == (1, 5)
    manager.submit(job_id, rfp_task["task_id"], empty_result(rfp_task))
    bid_task = manager.next_task(job_id)
    assert bid_task["label"] == "bid"
    assert len(bid_task["images"]) == 1
    assert bid_task["images"][0]["page"] == 3
    png = base64.b64decode(bid_task["images"][0]["png_base64"])
    assert png.startswith(b"\x89PNG")
    manager.submit(job_id, bid_task["task_id"], empty_result(bid_task))
    raw = manager.adapter(job_id).extract_document(load_pdf(BID_SCAN, "bid", "bid"))
    assert raw["chunk_records"][0]["scan_pages"] == [3]
    assert raw["chunk_records"][0]["scan_render_failures"] == []

    monkeypatch.setattr(harness, "PAGES_PER_TASK", 2)
    manager2, _ = make_manager()
    summary2 = manager2.begin(RFP, BID)
    ranges = []
    while True:
        task = manager2.next_task(summary2["job_id"])
        if task["task_id"] is None:
            break
        ranges.append((task["label"], task["page_start"], task["page_end"]))
        manager2.submit(summary2["job_id"], task["task_id"], empty_result(task))
    assert ranges == [("rfp", 1, 2), ("rfp", 3, 4), ("rfp", 5, 5),
                      ("bid", 1, 2), ("bid", 3, 4)]
    assert stub.calls == []


def test_out_of_range_evidence_rejected_and_task_stays_pending(monkeypatch):
    monkeypatch.setattr(harness, "PAGES_PER_TASK", 2)
    manager, _ = make_manager()
    job_id = manager.begin(RFP, BID)["job_id"]
    task = manager.next_task(job_id)
    bad = {"rules": [make_rule("price_limit", "price_limit", 3,
                               "须提供分包承担主体的资质等级证明",
                               amount="10", unit="万元/年", currency="CNY")],
           "facts": []}
    with pytest.raises(harness.ValidationError) as exc:
        manager.submit(job_id, task["task_id"], bad)
    assert exc.value.code == "invalid_result"
    assert manager.next_task(job_id)["task_id"] == task["task_id"]
    ok = manager.submit(job_id, task["task_id"], clean_result(task))
    assert ok["task_status"] == "submitted"


def test_cross_role_rejected_on_rfp_and_bid_tasks():
    manager, _ = make_manager()
    job_id = manager.begin(RFP, BID)["job_id"]
    rfp_task = manager.next_task(job_id)
    with pytest.raises(harness.CrossRoleError) as exc:
        manager.submit(job_id, rfp_task["task_id"],
                       {"rules": [], "facts": [copy.deepcopy(FACT_TEMPLATES[0][1])]})
    assert exc.value.code == "cross_role_forbidden"
    assert manager.next_task(job_id)["task_id"] == rfp_task["task_id"]
    manager.submit(job_id, rfp_task["task_id"], empty_result(rfp_task))
    bid_task = manager.next_task(job_id)
    with pytest.raises(harness.CrossRoleError):
        manager.submit(job_id, bid_task["task_id"],
                       {"rules": [copy.deepcopy(RULE_TEMPLATES[0][1])], "facts": []})
    assert manager.next_task(job_id)["task_id"] == bid_task["task_id"]


def test_omitted_and_essential_fields_rejected():
    manager, _ = make_manager()
    job_id = manager.begin(RFP, BID)["job_id"]
    task = manager.next_task(job_id)

    missing_amount_key = make_rule("price_limit", "price_limit", 2,
                                   "最高限价：10万元/年", amount="10",
                                   unit="万元/年", currency="CNY")
    del missing_amount_key["amount"]
    null_amount = make_rule("price_limit", "price_limit", 2,
                            "最高限价：10万元/年", amount=None,
                            unit="万元/年", currency="CNY")
    no_evidence = make_rule("price_limit", "price_limit", 2,
                            "最高限价：10万元/年", amount="10")
    del no_evidence["evidence"]
    blank_snippet = make_rule("price_limit", "price_limit", 2, "  ",
                              amount="10", unit="万元/年", currency="CNY")
    for bad_rule in (missing_amount_key, null_amount, no_evidence, blank_snippet):
        with pytest.raises(harness.ValidationError):
            manager.submit(job_id, task["task_id"],
                           {"rules": [bad_rule], "facts": []})
    assert manager.next_task(job_id)["task_id"] == task["task_id"]

    manager.submit(job_id, task["task_id"], empty_result(task))
    bid_task = manager.next_task(job_id)
    bad_fact = make_fact("auth_fact", "material_presence", 3, "授权书",
                         material_key=None, present=True)
    with pytest.raises(harness.ValidationError):
        manager.submit(job_id, bid_task["task_id"],
                       {"rules": [], "facts": [bad_fact]})


def test_early_finish_rejected_and_runner_not_called():
    manager, stub = make_manager()
    job_id = manager.begin(RFP, BID)["job_id"]
    with pytest.raises(harness.PendingTasksError) as exc:
        manager.finish(job_id)
    assert exc.value.code == "pending_tasks"
    assert exc.value.pending_count == 2
    assert stub.calls == []


def test_explicit_failure_preserves_prior_evidence_via_partial(monkeypatch):
    monkeypatch.setattr(harness, "PAGES_PER_TASK", 2)
    manager, stub = make_manager()
    job_id = manager.begin(RFP, BID)["job_id"]

    task = manager.next_task(job_id)  # rfp pages 1-2
    manager.submit(job_id, task["task_id"], clean_result(task))
    task = manager.next_task(job_id)  # rfp pages 3-4
    failed = manager.submit(
        job_id, task["task_id"],
        {"status": "unavailable", "code": "unreadable_page",
         "reason": "synthetic failure Bearer abc123"})
    assert failed["task_status"] == "unavailable"
    drive(manager, job_id)  # remaining rfp page 5 + bid tasks, clean

    with pytest.raises(ModelError) as exc:
        manager.adapter(job_id).extract_document(load_pdf(RFP, "rfp", "rfp"))
    err = exc.value
    assert [r["id"] for r in err.partial["rules"]] == ["price_limit"]
    records = [dict(r) for r in err.chunk_records]
    assert [(r["status"], r["reason_code"]) for r in records] == [
        ("success", None), ("failed", "chunk_failed"), ("success", None)]
    assert records[1]["rules_count"] == 0
    assert "abc123" not in records[1]["reason"]  # bearer secret redacted
    assert "unreadable_page" in records[1]["reason"]

    result = manager.finish(job_id)
    assert result["status"] == "incomplete"
    assert [r["id"] for r in stub.extracted["rfp"]["rules"]] == ["price_limit"]
    assert stub.extracted["rfp"]["chunk_records"][1]["status"] == "failed"


def test_pending_tasks_cannot_bypass_via_direct_adapter():
    manager, _ = make_manager()
    job_id = manager.begin(RFP, BID)["job_id"]
    with pytest.raises(ModelError) as exc:
        manager.adapter(job_id).extract_document(load_pdf(RFP, "rfp", "rfp"))
    assert exc.value.partial == {"rules": [], "facts": [],
                                 "image_candidates": []}
    records = [dict(r) for r in exc.value.chunk_records]
    assert records and all(r["status"] == "failed" for r in records)
    assert all(r["reason"] == "task_pending" for r in records)
    assert all(r["reason_code"] == "chunk_failed" for r in records)


def test_invalid_failure_forms_rejected():
    manager, _ = make_manager()
    job_id = manager.begin(RFP, BID)["job_id"]
    task = manager.next_task(job_id)
    for bad in ({"status": "failed"},
                {"status": "failed", "code": "bogus_code"},
                {"status": "failed", "code": "unavailable", "extra": 1},
                {"status": "mystery", "rules": [], "facts": []}):
        with pytest.raises(harness.ValidationError):
            manager.submit(job_id, task["task_id"], bad)
    assert manager.next_task(job_id)["task_id"] == task["task_id"]


def test_modified_input_fails_only_at_finish_hashbind(tmp_path):
    rfp_copy = tmp_path / "rfp.pdf"
    bid_copy = tmp_path / "bid.pdf"
    shutil.copyfile(RFP, rfp_copy)
    shutil.copyfile(BID, bid_copy)
    manager, stub = make_manager()

    job1 = manager.begin(rfp_copy, bid_copy)["job_id"]
    rfp_copy.write_bytes(rfp_copy.read_bytes() + b"%mutated")
    # Extraction runs on the begin-time snapshot; the HashBind check is
    # the single verification point, in finish.
    drive(manager, job1, empty_result)
    with pytest.raises(harness.InputChangedError) as exc:
        manager.finish(job1)
    assert exc.value.changed_labels == ["rfp"]
    assert stub.calls == []

    shutil.copyfile(RFP, rfp_copy)
    job2 = manager.begin(rfp_copy, bid_copy)["job_id"]
    drive(manager, job2, empty_result)
    first = manager.finish(job2)
    assert len(stub.calls) == 1
    bid_copy.write_bytes(bid_copy.read_bytes() + b"%mutated")
    with pytest.raises(harness.InputChangedError):
        manager.finish(job2)  # cached report invalidated by the HashBind
    assert manager.status(job2)["run_id"] is None
    shutil.copyfile(BID, bid_copy)
    second = manager.finish(job2)
    assert len(stub.calls) == 2
    assert second["report_id"] == first["report_id"]


def test_submit_idempotence_conflict_and_unknown_task():
    manager, _ = make_manager()
    job_id = manager.begin(RFP, BID)["job_id"]
    task = manager.next_task(job_id)
    result = empty_result(task)
    first = manager.submit(job_id, task["task_id"], result)
    assert first["replayed"] is False
    replay = manager.submit(job_id, task["task_id"], result)
    assert replay["replayed"] is True
    replay_str = manager.submit(job_id, task["task_id"], json.dumps(result))
    assert replay_str["replayed"] is True
    with pytest.raises(harness.ConflictError) as exc:
        manager.submit(job_id, task["task_id"], clean_result(task))
    assert exc.value.code == "conflicting_resubmit"
    with pytest.raises(harness.UnknownTaskError):
        manager.submit(job_id, "00000000-0000-4000-8000-000000000000", result)
    next_pending = manager.next_task(job_id)
    with pytest.raises(harness.ValidationError):
        manager.submit(job_id, next_pending["task_id"], "not json")


def test_independent_rerun_same_run_id_fresh_ids_stable_config(tmp_path):
    manager, stub = make_manager()
    store = tmp_path / "store"
    client = {"client": "opencode", "model": "muse-ember-1.1-free",
              "api_key": "do-not-keep-this-secret", "password": "nope"}
    confirmations = [{"id": "confirmed-1"}]
    summaries = []
    results = []
    for _ in range(2):
        summary = manager.begin(RFP, BID, report_dir=store, client=client,
                                confirmations=confirmations)
        summaries.append(summary)
        drive(manager, summary["job_id"])
        results.append(manager.finish(summary["job_id"]))

    assert summaries[0]["job_id"] != summaries[1]["job_id"]
    assert set(summaries[0]["task_ids"]).isdisjoint(summaries[1]["task_ids"])
    assert results[0]["report_id"] == results[1]["report_id"]
    assert results[0]["run_id"] == results[1]["run_id"]

    config_a = manager.adapter(summaries[0]["job_id"]).report_config()
    config_b = manager.adapter(summaries[1]["job_id"]).report_config()
    assert config_a == config_b == {
        "mode": "harness", "protocol": "bidgate-harness/1",
        "client": {"client": "opencode", "model": "muse-ember-1.1-free"}}
    dumped = json.dumps(config_a) + json.dumps(
        manager.status(summaries[0]["job_id"]))
    assert "do-not-keep-this-secret" not in dumped
    assert "confirmations" not in config_a
    assert manager.status(summaries[0]["job_id"])["confirmations"] == confirmations
    assert stub.calls[0]["confirmations"] == confirmations


def test_attachments_are_rfp_tasks_and_hash_bound_at_finish(tmp_path):
    att_copy = tmp_path / "attachment.pdf"
    shutil.copyfile(RFP, att_copy)
    manager, stub = make_manager()
    summary = manager.begin(RFP, BID, attachments=[att_copy])
    assert [i["label"] for i in summary["inputs"]] == \
        ["rfp", "attachment1", "bid"]
    assert summary["inputs"][1]["role"] == "rfp"
    assert summary["inputs"][1]["pages"] == 5

    def att_result(task):
        if task["label"] == "attachment1" \
                and task["page_start"] <= 2 <= task["page_end"]:
            return {"rules": [make_rule(
                "attachment_price", "price_limit", 2, "最高限价：10万元/年",
                amount="10", unit="万元/年", currency="CNY")], "facts": []}
        return {"rules": [], "facts": []}

    drive(manager, summary["job_id"], att_result)
    raw = manager.adapter(summary["job_id"]).extract_document(
        load_pdf(att_copy, "rfp", "attachment1"))
    assert [r["id"] for r in raw["rules"]] == ["attachment_price"]
    assert raw["facts"] == []
    manager.finish(summary["job_id"])
    assert stub.calls[0]["attachments"] == [att_copy]
    assert [r["id"] for r in stub.extracted["attachment1"]["rules"]] == \
        ["attachment_price"]

    job2 = manager.begin(RFP, BID, attachments=[att_copy])["job_id"]
    drive(manager, job2, empty_result)
    att_copy.write_bytes(att_copy.read_bytes() + b"%mutated")
    with pytest.raises(harness.InputChangedError) as exc:
        manager.finish(job2)
    assert "attachment1" in exc.value.changed_labels


def test_capacity_cancel_and_lazy_expiry(monkeypatch):
    monkeypatch.setattr(harness, "MAX_JOBS", 1)
    manager, _ = make_manager()
    job_id = manager.begin(RFP, BID)["job_id"]
    with pytest.raises(harness.CapacityError) as exc:
        manager.begin(RFP, BID)
    assert exc.value.code == "capacity_exceeded"

    cancelled = manager.cancel(job_id)
    assert cancelled["status"] == "cancelled"
    with pytest.raises(harness.UnknownJobError):
        manager.status(job_id)

    job_id2 = manager.begin(RFP, BID)["job_id"]
    # White-box idle backdating: expiry is lazy, checked on access.
    manager._jobs[job_id2].touched -= harness.JOB_IDLE_TTL_SECONDS + 1
    with pytest.raises(harness.UnknownJobError):
        manager.status(job_id2)


def test_default_engine_without_adapter_support_fails_closed():
    # Base engine.run_check has no extraction_adapter yet (engine scope owns
    # it); finish calls it directly and must refuse, never invoke a model.
    manager = harness.HarnessJobManager()
    job_id = manager.begin(RFP, BID)["job_id"]
    drive(manager, job_id, empty_result)
    with pytest.raises(harness.EngineAdapterUnsupportedError) as exc:
        manager.finish(job_id)
    assert exc.value.code == "engine_adapter_unsupported"


def test_new_manager_loses_job_but_report_store_and_rerun_persist(tmp_path):
    stub = StubRunner()
    store = tmp_path / "store"
    manager1 = harness.HarnessJobManager(engine_runner=stub)
    job1 = manager1.begin(RFP, BID, report_dir=store)["job_id"]
    drive(manager1, job1)
    first = manager1.finish(job1)
    assert (store / f"{first['run_id']}.json").is_file()

    manager2 = harness.HarnessJobManager(engine_runner=stub)
    with pytest.raises(harness.UnknownJobError):
        manager2.status(job1)  # in-memory only: no job-state persistence
    job2 = manager2.begin(RFP, BID, report_dir=store)["job_id"]
    assert job2 != job1
    drive(manager2, job2)
    second = manager2.finish(job2)
    assert second["run_id"] == first["run_id"]
    assert len(stub.calls) == 2


def test_unknown_job_and_invalid_begin_inputs(tmp_path):
    manager, _ = make_manager()
    with pytest.raises(harness.UnknownJobError):
        manager.status("00000000-0000-4000-8000-000000000000")
    with pytest.raises(harness.InvalidInputError):
        manager.begin(tmp_path / "missing.pdf", BID)
    text_file = tmp_path / "not-a-pdf.txt"
    text_file.write_text("synthetic", encoding="utf-8")
    with pytest.raises(harness.InvalidInputError):
        manager.begin(text_file, BID)
    with pytest.raises(harness.InvalidInputError):
        manager.begin(RFP, BID, attachments=[text_file])


def test_image_candidates_validated_and_invalid_dropped():
    manager, _ = make_manager()
    job_id = manager.begin(RFP, BID_SCAN)["job_id"]
    rfp_task = manager.next_task(job_id)
    manager.submit(job_id, rfp_task["task_id"], empty_result(rfp_task))
    bid_task = manager.next_task(job_id)
    price_fact = [f for f in clean_result(bid_task)["facts"]
                  if f["id"] == "bid_price"]
    bad_expiry = make_candidate(candidate_id="bad-expiry")
    bad_expiry["apparent_fields"]["expiry_date"] = "2026-02-30"  # not real
    validity_claim = make_candidate(candidate_id="validity-claim")
    validity_claim["apparent_fields"]["electronic_signature_valid"] = True
    wrong_page = make_candidate(page=2, candidate_id="wrong-page")
    result = {
        "rules": [], "facts": price_fact,
        "image_candidates": [bad_expiry, validity_claim, wrong_page,
                             make_candidate()],
    }
    # Invalid candidates drop (risk-parser semantics); submit survives.
    manager.submit(job_id, bid_task["task_id"], result)
    raw = manager.adapter(job_id).extract_document(
        load_pdf(BID_SCAN, "bid", "bid"))
    assert len(raw["image_candidates"]) == 1
    candidate = raw["image_candidates"][0]
    assert candidate["id"] == "cand1" and candidate["page"] == 3
    assert candidate["bbox"] == {"x0": 0.1, "y0": 0.1, "x1": 0.6, "y1": 0.4}
    assert candidate["role"] == "bid"
    assert candidate["source_label"] == "bid"
    assert candidate["source_sha256"] == \
        hashlib.sha256(BID_SCAN.read_bytes()).hexdigest()
    assert candidate["apparent_fields"]["readable"] is True
    assert raw["chunk_records"][0]["image_candidates_count"] == 1


def test_report_config_without_client_is_stable_minimum():
    manager, _ = make_manager()
    job_id = manager.begin(RFP, BID)["job_id"]
    assert manager.adapter(job_id).report_config() == {
        "mode": "harness", "protocol": "bidgate-harness/1"}
