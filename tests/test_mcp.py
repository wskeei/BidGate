"""Protocol and parity tests for the staged MCP adapter.

The MCP server makes no model call. The test acts as the one active
host model: it loops over extraction tasks and submits the canned
fixture extraction for each document. Finish must then match the
direct CLI report on status and findings. The exact saved-report
fingerprint is checked through ``get_finding`` on a CLI-saved report.
The harness, engine, and reports modules are the real integrated ones.
"""
from __future__ import annotations

import asyncio
import json
import os
import pathlib
import shutil
import subprocess
import sys
import types

import pytest

from bidgate import mcp_server
from bidgate.harness import HarnessJobManager
from mcp.server.fastmcp.exceptions import ToolError

ROOT = pathlib.Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
TEST_FILE = pathlib.Path(__file__).resolve()
FIXTURES = ROOT / "tests" / "fixtures"
FAKE = FIXTURES / "fake_responses"
CLI_SCRIPT = pathlib.Path(sys.executable).parent / "bidgate"
CLI_CMD = [str(CLI_SCRIPT)] if CLI_SCRIPT.exists() else [sys.executable, "-m", "bidgate.cli"]


def _workspace(tmp_path: pathlib.Path) -> tuple[pathlib.Path, pathlib.Path]:
    ws = tmp_path / "ws"
    ws.mkdir()
    for name in ("rfp.pdf", "bid_clean.pdf", "bid_over_limit.pdf",
                 "bid_missing_auth.pdf", "bid_scan_unreadable.pdf"):
        shutil.copy(FIXTURES / name, ws / name)
    return ws, ws / ".bidgate" / "runs"


def _fake_json(name: str) -> dict:
    return json.loads((FAKE / f"{name}.json").read_text(encoding="utf-8"))


# -- protocol helpers -----------------------------------------------------------

def _is_error(result) -> bool:
    return bool(getattr(result, "isError", getattr(result, "is_error", False)))


def _texts(result) -> list[str]:
    return [item.text for item in (getattr(result, "content", []) or [])
            if getattr(item, "text", None) is not None]


def _payload(result) -> dict:
    assert not _is_error(result), _texts(result)
    structured = getattr(result, "structuredContent", None)
    if structured is None:
        structured = getattr(result, "structured_content", None)
    if isinstance(structured, dict):
        return structured
    return json.loads(_texts(result)[0])


def _error_text(result) -> str:
    assert _is_error(result), _texts(result)
    return "\n".join(_texts(result))


async def _with_session(ws, tmp_path, scenario, report_dir=None):
    from mcp import ClientSession
    from mcp.client.stdio import StdioServerParameters, stdio_client

    script = pathlib.Path(sys.executable).parent / "bidgate-mcp"
    base = [str(script)] if script.exists() else [sys.executable, "-m", "bidgate.mcp_server"]
    args = [*base, "--workspace", str(ws)]
    if report_dir is not None:
        args += ["--report-dir", str(report_dir)]
    params = StdioServerParameters(
        command=sys.executable,
        args=args,
        cwd=str(ws),
    )
    async with stdio_client(params) as (read, write):
        async with ClientSession(read, write) as session:
            await session.initialize()
            return await scenario(session)


def _run_protocol(ws, tmp_path, scenario, report_dir=None):
    return asyncio.run(_with_session(ws, tmp_path, scenario, report_dir))


def _canned_for(fake_name: str, label: str, seen: set, task_payload=None) -> dict:
    """Submit canned items on the task containing their evidence page."""
    data = _fake_json(fake_name)
    source = None
    if label == "rfp":
        source = ("rules", data["rfp"].get("rules", []))
    elif label == "bid":
        source = ("facts", data["bid"].get("facts", []))
    if source is None:
        return {"rules": [], "facts": [], "image_candidates": []}
    kind, items = source
    doc = (task_payload or {}).get("document") or {}
    start = doc.get("page_start") or (task_payload or {}).get("page_start")
    end = doc.get("page_end") or (task_payload or {}).get("page_end")
    chosen = []
    for item in items:
        marker = (kind, item.get("id"))
        if marker in seen:
            continue
        pages = [ev.get("page") for ev in item.get("evidence") or []]
        if start is None or any(isinstance(p, int) and start <= p <= end for p in pages):
            chosen.append(item)
            seen.add(marker)
    out = {"rules": [], "facts": [], "image_candidates": []}
    out[kind] = chosen
    return out


async def _staged_loop(session, fake_name, args, collect=None):
    started = _payload(await session.call_tool("check_bid", args))
    seen: set = set()
    last_progress = None
    while True:
        result = await session.call_tool(
            "get_extraction_task", {"job_id": started["job_id"]})
        assert not _is_error(result), _texts(result)
        payload = _payload(result)
        if collect is not None:
            collect(result, payload)
        if payload.get("task_id") is None:
            break
        submission = _canned_for(fake_name, payload["document"]["label"], seen, payload)
        last_progress = _payload(await session.call_tool(
            "submit_extraction",
            {"job_id": started["job_id"], "task_id": payload["task_id"],
             "result": submission}))
    finished = _payload(await session.call_tool(
        "finish_check", {"job_id": started["job_id"]}))
    return started, last_progress, finished


def _run_cli(fake_name: str, bid_name: str) -> dict:
    env = dict(os.environ)
    env["BIDGATE_MODEL_MODE"] = "fake"
    env["BIDGATE_FAKE_MODEL_FILE"] = str(FAKE / f"{fake_name}.json")
    env["PYTHONPATH"] = str(SRC) + (os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else "")
    env.pop("BIDGATE_MODEL_NAME", None)
    env.pop("BIDGATE_MODEL_API_KEY", None)
    proc = subprocess.run(
        [*CLI_CMD, "check", "--rfp", str(FIXTURES / "rfp.pdf"),
         "--bid", str(FIXTURES / bid_name), "--json"],
        capture_output=True, text=True, env=env, timeout=120, cwd=str(ROOT),
    )
    assert proc.returncode in (0, 1, 2), proc.stderr
    return json.loads(proc.stdout)


def _by_rule(findings):
    return {f["rule_id"]: f for f in findings}


# -- protocol surface -----------------------------------------------------------

def test_protocol_lists_staged_tools_without_model_or_output_fields(tmp_path):
    ws, _rd = _workspace(tmp_path)

    async def scenario(session):
        tools = await session.list_tools()
        by_name = {t.name: t for t in tools.tools}
        assert set(by_name) == {
            "check_bid", "get_extraction_task", "submit_extraction",
            "finish_check", "get_finding"}
        check_schema = by_name["check_bid"].inputSchema
        assert set(check_schema["required"]) == {"rfp", "bid"}
        for banned in ("report_dir", "output_path", "model", "client", "api_key"):
            assert banned not in check_schema["properties"]
        assert set(by_name["get_extraction_task"].inputSchema["required"]) == {"job_id"}
        assert set(by_name["submit_extraction"].inputSchema["required"]) == {
            "job_id", "task_id", "result"}
        assert set(by_name["finish_check"].inputSchema["required"]) == {"job_id"}
        assert set(by_name["get_finding"].inputSchema["required"]) == {"run_id", "rule_id"}
        return True

    assert _run_protocol(ws, tmp_path, scenario)


def test_module_help_mentions_page_bound(tmp_path):
    env = dict(os.environ)
    env["PYTHONPATH"] = str(SRC)
    proc = subprocess.run(
        [sys.executable, "-m", "bidgate.mcp_server", "--help"],
        capture_output=True, text=True, env=env, timeout=60, cwd=str(ROOT),
    )
    assert proc.returncode == 0, proc.stderr
    assert "--workspace" in proc.stdout
    assert "--report-dir" in proc.stdout
    assert "pages" not in proc.stdout.split("--report-dir")[1].splitlines()[0]


# -- staged loop with CLI parity --------------------------------------------------

def test_staged_clean_loop_matches_cli(tmp_path):
    ws, rd = _workspace(tmp_path)
    collected = []

    def collect(result, payload):
        images = [c for c in result.content if getattr(c, "type", None) == "image"]
        collected.append((payload, images))

    async def scenario(session):
        started, progress, finished = await _staged_loop(
            session, "clean", {"rfp": "rfp.pdf", "bid": "bid_clean.pdf"}, collect)
        got = _payload(await session.call_tool(
            "get_finding",
            {"run_id": finished["run_id"], "rule_id": "price_limit"}))
        return started, progress, finished, got

    started, progress, finished, got = _run_protocol(ws, tmp_path, scenario)
    cli_report = _run_cli("clean", "bid_clean.pdf")

    assert started["mode"] == "staged_extraction"
    assert started["job_id"]
    assert started["next_action"] == {
        "tool": "get_extraction_task", "arguments": {"job_id": started["job_id"]}}
    assert [d["label"] for d in started["documents"]] == ["rfp", "bid"]
    assert progress["complete"] is True
    assert progress["next_action"]["tool"] == "finish_check"
    assert "model" not in started and "client" not in started
    # Bounded tasks: every task payload fits the requested page bound.
    for payload, _images in collected[:-1]:
        assert payload["task_id"]
        assert len(payload["pages"]) <= 5
        assert payload["schema"]["required"] == ["rules", "facts"]
        assert "data" not in payload["pages"][0]

    assert finished["job_id"] == started["job_id"]
    assert finished["status"] == cli_report["status"] == "pass"
    assert finished["run_id"].startswith("run-")
    assert finished["report_id"] and finished["report_id"] != finished["job_id"]
    assert len(finished["fingerprint"]) == 64
    assert len(cli_report.get("fingerprint") or "") == 64
    # Fingerprints differ across execution modes by design. The same
    # saved report fingerprint is checked in
    # test_get_finding_reads_cli_saved_report_with_same_fingerprint.

    mine = _by_rule(finished["findings"])
    theirs = _by_rule(cli_report["findings"])
    assert set(mine) == set(theirs)
    for rule_id, cli_finding in theirs.items():
        item = mine[rule_id]
        assert item["status"] == cli_finding["status"]
        assert item["mandatory"] == cli_finding["mandatory"]
        assert item["reasons"] == cli_finding["reasons"]
        assert item["details"] == cli_finding["details"]
        assert [e["page"] for e in item["rule_evidence"]] == \
            [e["page"] for e in cli_finding["rule_evidence"]]
        assert [e["page"] for e in item["bid_evidence"]] == \
            [e["page"] for e in cli_finding["bid_evidence"]]

    stored = json.loads((rd / f"{finished['run_id']}.json").read_text(encoding="utf-8"))
    assert stored["status"] == "pass"
    assert stored["fingerprint"] == finished["fingerprint"]
    assert stored["findings"] == cli_report["findings"]

    assert got["run_id"] == finished["run_id"]
    assert got["report_status"] == "pass"
    assert got["finding"]["status"] == "pass"
    assert got["finding"]["rule_evidence"][0]["path"] == "rfp.pdf"
    assert got["finding"]["bid_evidence"][0]["path"] == "bid_clean.pdf"


def test_get_finding_reads_cli_saved_report_with_same_fingerprint(tmp_path):
    ws, _rd = _workspace(tmp_path)
    cli_rd = ws / "cli-runs"
    env = dict(os.environ)
    env["BIDGATE_MODEL_MODE"] = "fake"
    env["BIDGATE_FAKE_MODEL_FILE"] = str(FAKE / "clean.json")
    env["PYTHONPATH"] = str(SRC)
    proc = subprocess.run(
        [sys.executable, "-m", "bidgate.cli", "check",
         "--rfp", str(ws / "rfp.pdf"), "--bid", str(ws / "bid_clean.pdf"),
         "--report-dir", str(cli_rd), "--json"],
        capture_output=True, text=True, env=env, timeout=120, cwd=str(ws),
    )
    assert proc.returncode == 0, proc.stderr
    cli_report = json.loads(proc.stdout)
    assert cli_report["status"] == "pass"

    async def scenario(session):
        return _payload(await session.call_tool(
            "get_finding",
            {"run_id": cli_report["run_id"], "rule_id": "price_limit"}))

    got = _run_protocol(ws, tmp_path, scenario, report_dir=cli_rd)
    assert got["fingerprint"] == cli_report["fingerprint"]
    assert got["run_id"] == cli_report["run_id"]
    assert got["report_status"] == cli_report["status"]
    assert got["finding"]["status"] == "pass"
    assert got["finding"]["rule_evidence"][0]["page"] == 2
    assert got["finding"]["bid_evidence"][0]["page"] == 2


def test_staged_over_limit_first_priority(tmp_path):
    ws, _rd = _workspace(tmp_path)

    async def scenario(session):
        _started, _progress, finished = await _staged_loop(
            session, "over_limit", {"rfp": "rfp.pdf", "bid": "bid_over_limit.pdf"})
        return finished

    finished = _run_protocol(ws, tmp_path, scenario)
    assert finished["status"] == "fail"
    first = finished["findings"][0]
    assert first["priority"] == 1
    assert first["rule_id"] == "price_limit"
    assert first["status"] == "fail"
    assert first["reasons"] == ["price_exceeds_limit"]
    assert first["unresolved_classification"] == "blocking_failure"
    assert first["details"]["bid_base_amount"] == "120000"
    assert first["rule_evidence"][0]["path"] == "rfp.pdf"
    assert first["bid_evidence"][0]["path"] == "bid_over_limit.pdf"


def test_scan_page_task_carries_image_content(tmp_path):
    ws, _rd = _workspace(tmp_path)
    seen_images = []
    seen_payloads = []

    def collect(result, payload):
        images = [c for c in result.content if getattr(c, "type", None) == "image"]
        if images:
            seen_images.extend(images)
            seen_payloads.append(payload)

    async def scenario(session):
        return await _staged_loop(
            session, "scan_unreadable",
            {"rfp": "rfp.pdf", "bid": "bid_scan_unreadable.pdf"}, collect)

    _started, _progress, finished = _run_protocol(ws, tmp_path, scenario)
    assert seen_images, "scan/low-text page must return ImageContent"
    assert all(getattr(img, "mimeType", "") == "image/png" for img in seen_images)
    assert any(3 in (p.get("image_pages") or []) for p in seen_payloads)
    assert finished["status"] == "incomplete"


def test_protocol_errors_are_explicit(tmp_path):
    ws, rd = _workspace(tmp_path)

    async def scenario(session):
        started = _payload(await session.call_tool(
            "check_bid", {"rfp": "rfp.pdf", "bid": "bid_clean.pdf"}))
        job_id = started["job_id"]
        early_finish = _error_text(await session.call_tool(
            "finish_check", {"job_id": job_id}))
        task = _payload(await session.call_tool(
            "get_extraction_task", {"job_id": job_id}))
        bad_submit = _error_text(await session.call_tool(
            "submit_extraction",
            {"job_id": job_id, "task_id": task["task_id"],
             "result": {"rules": [{"id": "x"}], "facts": []}}))
        retry_task = _payload(await session.call_tool(
            "get_extraction_task", {"job_id": job_id}))
        unknown_job = _error_text(await session.call_tool(
            "get_extraction_task", {"job_id": "no-such-job"}))
        unknown_task = _error_text(await session.call_tool(
            "submit_extraction",
            {"job_id": job_id, "task_id": "no-such-task",
             "result": {"rules": [], "facts": []}}))
        outside = _error_text(await session.call_tool(
            "check_bid", {"rfp": str(FIXTURES / "rfp.pdf"), "bid": "bid_clean.pdf"}))
        seen: set = set()
        payload = task
        while payload.get("task_id"):
            if payload["task_id"] == task["task_id"]:
                submission = _canned_for("clean", payload["document"]["label"], seen, payload)
            else:
                submission = _canned_for("clean", payload["document"]["label"], seen, payload)
            _payload(await session.call_tool(
                "submit_extraction",
                {"job_id": job_id, "task_id": payload["task_id"], "result": submission}))
            payload = _payload(await session.call_tool(
                "get_extraction_task", {"job_id": job_id}))
        finished = _payload(await session.call_tool("finish_check", {"job_id": job_id}))
        missing_run = _error_text(await session.call_tool(
            "get_finding", {"run_id": "run-missing1", "rule_id": "price_limit"}))
        unknown_rule = _error_text(await session.call_tool(
            "get_finding", {"run_id": finished["run_id"], "rule_id": "no_such_rule"}))
        return (early_finish, bad_submit, retry_task, unknown_job, unknown_task,
                outside, missing_run, unknown_rule, finished)

    (early_finish, bad_submit, retry_task, unknown_job, unknown_task,
     outside, missing_run, unknown_rule, finished) = _run_protocol(ws, tmp_path, scenario)
    assert "pending_tasks" in early_finish
    assert "invalid_result" in bad_submit
    assert retry_task["task_id"]  # task stayed pending after bad submit
    assert "unknown_job" in unknown_job
    assert "unknown_task" in unknown_task
    assert "out_of_root_rfp" in outside
    assert "run_not_found" in missing_run
    assert "finding_not_found" in unknown_rule
    assert [p.name for p in rd.glob("run-*.json")] == [f"{finished['run_id']}.json"]


def test_get_finding_rejects_stale_after_source_change(tmp_path):
    ws, _rd = _workspace(tmp_path)

    async def scenario(session):
        _s, _p, finished = await _staged_loop(
            session, "clean", {"rfp": "rfp.pdf", "bid": "bid_clean.pdf"})
        shutil.copy(FIXTURES / "bid_over_limit.pdf", ws / "bid_clean.pdf")
        return _error_text(await session.call_tool(
            "get_finding", {"run_id": finished["run_id"], "rule_id": "price_limit"}))

    stale = _run_protocol(ws, tmp_path, scenario)
    assert "stale_report" in stale
    assert "source_changed" in stale or "fingerprint_mismatch" in stale


def test_attachments_get_tender_tasks(tmp_path):
    ws, _rd = _workspace(tmp_path)
    shutil.copy(FIXTURES / "bid_clean.pdf", ws / "attachment.pdf")
    labels = []

    def collect(_result, payload):
        if payload.get("document"):
            labels.append(payload["document"]["label"])

    async def scenario(session):
        started, _progress, finished = await _staged_loop(
            session, "clean",
            {"rfp": "rfp.pdf", "bid": "bid_clean.pdf",
             "attachments": ["attachment.pdf"]}, collect)
        return started, finished

    started, finished = _run_protocol(ws, tmp_path, scenario)
    assert [d["label"] for d in started["documents"]] == ["rfp", "attachment1", "bid"]
    assert started["documents"][1]["role"] == "rfp"
    assert "attachment1" in labels
    assert finished["status"] == "pass"


# -- direct boundary units ----------------------------------------------------

def test_resolve_config_defaults(tmp_path):
    config = mcp_server.resolve_config(workspace=tmp_path, env={})
    assert not hasattr(config, "pages_per_request")
    assert config.report_dir == (tmp_path / ".bidgate" / "runs").resolve()


def test_resolve_under_workspace_rejects_symlink_escape(tmp_path):
    ws, _rd = _workspace(tmp_path)
    outside = tmp_path / "outside.pdf"
    shutil.copy(FIXTURES / "rfp.pdf", outside)
    (ws / "linked.pdf").symlink_to(outside)
    with pytest.raises(ToolError, match="out_of_root_rfp"):
        mcp_server.resolve_under_workspace(ws, "linked.pdf", "rfp")


def test_missing_input_begins_no_job(tmp_path):
    ws, rd = _workspace(tmp_path)
    manager = HarnessJobManager()
    config = mcp_server.McpConfig(workspace=ws.resolve(), report_dir=rd)
    with pytest.raises(ToolError, match="input_not_found_bid"):
        mcp_server.check_bid_with_config(
            config, "rfp.pdf", "missing.pdf", manager=manager)
    assert not list(rd.glob("*.json")) if rd.exists() else True


def test_summary_priority_order_and_region_passthrough():
    report = {
        "status": "incomplete",
        "run_id": "run-20261209T000000Z-abcdef012345",
        "fingerprint": "f" * 64,
        "findings": [
            {"rule_id": "z_pass", "kind": "required_material", "status": "pass",
             "mandatory": True, "reasons": [], "details": {},
             "rule_evidence": [], "bid_evidence": []},
            {"rule_id": "a_unknown_opt", "kind": "required_material",
             "status": "unknown", "mandatory": False, "reasons": ["r"],
             "details": {}, "rule_evidence": [
                 {"role": "rfp", "file": "rfp.pdf", "page": 1,
                  "snippet": "x" * 300, "region": {"x0": 0.1, "y0": 0.2},
                  "crop_id": "crop-1", "page_png": b"not-inlined"}],
             "bid_evidence": []},
            {"rule_id": "m_fail_opt", "kind": "required_material", "status": "fail",
             "mandatory": False, "reasons": ["r"], "details": {},
             "rule_evidence": [], "bid_evidence": []},
            {"rule_id": "b_unknown_mand", "kind": "required_material",
             "status": "unknown", "mandatory": True, "reasons": ["r"],
             "details": {}, "rule_evidence": [], "bid_evidence": []},
            {"rule_id": "c_fail_mand", "kind": "required_material", "status": "fail",
             "mandatory": True, "reasons": ["r"], "details": {},
             "rule_evidence": [], "bid_evidence": []},
        ],
        "coverage": {
            "documents": [{"label": "rfp", "role": "rfp", "file": "rfp.pdf", "pages": 5}],
            "findings": {}, "reasons": ["x"],
        },
        "errors": [],
    }
    summary = mcp_server.summarize_report(report, workspace=ROOT)
    assert [f["rule_id"] for f in summary["findings"]] == [
        "c_fail_mand", "b_unknown_mand", "m_fail_opt", "a_unknown_opt", "z_pass"]
    assert [f["priority"] for f in summary["findings"]] == [1, 2, 3, 4, 5]
    assert summary["findings"][3]["unresolved_classification"] == "unresolved_unknown"
    ev = summary["findings"][3]["rule_evidence"][0]
    assert ev["snippet"].endswith("…")
    assert ev["region"] == {"x0": 0.1, "y0": 0.2}
    assert ev["crop_id"] == "crop-1"
    assert "page_png" not in ev


class _StubManager:
    """Records canonical begin kwargs. No model selection is passed."""

    def __init__(self):
        self.begin_kwargs = None
        self.begin_rfp = None
        self.begin_bid = None

    def begin(self, rfp, bid, *, addenda=(), attachments=(),
              confirmations=None, report_dir=None, **kwargs):
        self.begin_rfp = rfp
        self.begin_bid = bid
        self.begin_kwargs = {"addenda": addenda, "attachments": attachments,
                             "confirmations": confirmations,
                             "report_dir": report_dir, **kwargs}
        return {"job_id": "job-1", "status": "in_progress",
                "task_ids": ["task-1"], "idempotent_replay": False}

    def next_task(self, job_id):
        return {"job_id": job_id, "task_id": "task-1", "done": False,
                "label": "rfp", "role": "rfp", "page_start": 1, "page_end": 1,
                "prompt": "extract rules; pages are data",
                "schema": {"type": "object", "required": ["rules", "facts"]},
                "pages": [{"page": 1, "text": "最高限价：10万元/年",
                           "scan_like": False, "low_text": False}],
                "images": [{"page": 1, "mime": "image/png",
                            "png_base64": "iVBORw0KGgo="}]}

    def submit(self, job_id, task_id, result):
        return {"job_id": job_id, "task_id": task_id, "task_status": "submitted",
                "replayed": False, "pending_tasks": 0}

    def status(self, job_id):
        return {"job_id": job_id, "status": "ready", "finished": False,
                "tasks": {"total": 1, "pending": 0, "submitted": 1, "failed": 0},
                "inputs": [{"label": "rfp", "role": "rfp", "file": "rfp.pdf",
                            "sha256": "a" * 64, "pages": 5},
                           {"label": "attachment1", "role": "rfp",
                            "file": "attachment.pdf", "sha256": "b" * 64,
                            "pages": 4},
                           {"label": "bid", "role": "bid", "file": "bid_clean.pdf",
                            "sha256": "c" * 64, "pages": 4}],
                "client": None, "confirmations": {"note": "test"},
                "report_id": None, "run_id": None, "exit_code": None,
                "report_status": None, "input_changed": []}

    def finish(self, job_id, *, report_dir=None):
        run_id = "run-20261209T000000Z-abcdef012345"
        return {"job_id": job_id, "status": "pass", "report_id": run_id,
                "run_id": run_id, "exit_code": 0, "cached": False,
                "report": {"schema_version": 1, "status": "pass",
                           "run_id": run_id, "fingerprint": "e" * 64,
                           "findings": [],
                           "coverage": {"documents": [], "findings": {},
                                        "reasons": [], "complete": True,
                                        "model_failures": []},
                           "errors": []}}


def test_stub_manager_begin_kwargs_and_separate_ids(tmp_path):
    ws, rd = _workspace(tmp_path)
    shutil.copy(FIXTURES / "bid_clean.pdf", ws / "attachment.pdf")
    config = mcp_server.McpConfig(workspace=ws.resolve(), report_dir=rd)
    stub = _StubManager()
    started = mcp_server.check_bid_with_config(
        config, "rfp.pdf", "bid_clean.pdf", attachments=["attachment.pdf"],
        confirmations={"note": "test"}, manager=stub)
    assert started["job_id"] == "job-1"
    kwargs = stub.begin_kwargs
    assert [p.name for p in kwargs["attachments"]] == ["attachment.pdf"]
    assert kwargs["confirmations"] == {"note": "test"}
    assert kwargs["report_dir"] == rd
    assert "client" not in kwargs and "model" not in kwargs

    outcome = mcp_server.get_extraction_task_with_config(config, "job-1", manager=stub)
    assert outcome["payload"]["prompt"] == "extract rules; pages are data"
    assert outcome["payload"]["schema"]["required"] == ["rules", "facts"]
    assert outcome["images"][0]["mime"] == "image/png"
    assert "png_base64" not in outcome["payload"]
    assert "iVBORw0KGgo=" not in json.dumps(outcome["payload"])

    progress = mcp_server.submit_extraction_with_config(
        config, "job-1", "task-1", {"rules": [], "facts": []}, manager=stub)
    assert progress["complete"] is True
    assert progress["next_action"] == {
        "tool": "finish_check", "arguments": {"job_id": "job-1"}}

    finished = mcp_server.finish_check_with_config(config, "job-1", manager=stub)
    # The engine persisted the report. run_id and report_id are the
    # engine run id exactly, supplied separately from job_id.
    assert finished["run_id"] == "run-20261209T000000Z-abcdef012345"
    assert finished["report_id"] == finished["run_id"]
    assert finished["job_id"] == "job-1"
    assert finished["fingerprint"] == "e" * 64
    assert stub.begin_rfp.name == "rfp.pdf"
    assert stub.begin_bid.name == "bid_clean.pdf"


def test_explicit_failed_task_finishes_incomplete(tmp_path):
    ws, rd = _workspace(tmp_path)
    config = mcp_server.McpConfig(workspace=ws.resolve(), report_dir=rd)
    manager = HarnessJobManager()
    started = mcp_server.check_bid_with_config(
        config, "rfp.pdf", "bid_clean.pdf", manager=manager)
    while True:
        outcome = mcp_server.get_extraction_task_with_config(
            config, started["job_id"], manager=manager)
        payload = outcome["payload"]
        if payload["task_id"] is None:
            break
        progress = mcp_server.submit_extraction_with_config(
            config, started["job_id"], payload["task_id"],
            {"status": "failed", "code": "unreadable_page", "reason": "test"},
            manager=manager)
        assert progress["task_status"] == "failed"
    finished = mcp_server.finish_check_with_config(
        config, started["job_id"], manager=manager)
    assert finished["status"] == "incomplete"
    # Every task failed, so no model extraction exists; the findings
    # are the deterministic backstop rules from the tender text alone,
    # each unknown without bid facts.
    assert {item["rule_id"] for item in finished["findings"]} == {
        "authorization_required", "subcontract_evidence"}
    assert all(item["status"] == "unknown" for item in finished["findings"])


def test_get_finding_rejects_invalid_evidence_page(tmp_path, monkeypatch):
    ws, rd = _workspace(tmp_path)
    config = mcp_server.McpConfig(workspace=ws.resolve(), report_dir=rd)
    report = {
        "schema_version": 1,
        "run_id": "run-20261209T000000Z-abcdef012345",
        "fingerprint": "f" * 64,
        "status": "pass",
        "inputs": {"sources": [
            {"id": "rfp", "label": "rfp", "role": "rfp", "path": str(ws / "rfp.pdf"),
             "file": "rfp.pdf", "sha256": "a" * 64, "pages": 5},
            {"id": "bid", "label": "bid", "role": "bid", "path": str(ws / "bid_clean.pdf"),
             "file": "bid_clean.pdf", "sha256": "b" * 64, "pages": 5},
        ]},
        "findings": [{
            "rule_id": "price_limit", "kind": "price_limit", "status": "pass",
            "mandatory": True, "reasons": [], "details": {},
            "rule_evidence": [{"role": "rfp", "file": "rfp.pdf", "page": 99,
                               "snippet": "最高限价：10万元/年"}],
            "bid_evidence": [{"role": "bid", "file": "bid_clean.pdf", "page": 2,
                              "snippet": "投标总价：95000元/年"}],
        }],
        "coverage": {"documents": [
            {"label": "rfp", "role": "rfp", "file": "rfp.pdf", "pages": 5},
            {"label": "bid", "role": "bid", "file": "bid_clean.pdf", "pages": 5},
        ]},
    }
    fake_reports = types.SimpleNamespace(
        load_report=lambda report_dir, run_id: report,
        validate_saved_report=lambda report_dir, run_id, check_sources=True: {
            "valid": True, "stale": False, "status": "ok", "reasons": []},
    )
    monkeypatch.setattr(mcp_server, "_reports_module", fake_reports)
    with pytest.raises(ToolError, match="invalid_evidence_page"):
        mcp_server.get_finding_with_config(
            config, "run-20261209T000000Z-abcdef012345", "price_limit")


def test_get_finding_rejects_out_of_root_input_before_verification(tmp_path, monkeypatch):
    ws, rd = _workspace(tmp_path)
    outside = tmp_path / "outside.pdf"
    shutil.copy(FIXTURES / "rfp.pdf", outside)
    config = mcp_server.McpConfig(workspace=ws.resolve(), report_dir=rd)
    report = {
        "schema_version": 1,
        "run_id": "run-20261209T000000Z-abcdef012345",
        "fingerprint": "f" * 64,
        "status": "pass",
        "inputs": {"sources": [
            {"id": "rfp", "label": "rfp", "role": "rfp", "path": str(outside),
             "file": "outside.pdf", "sha256": "a" * 64, "pages": 5},
            {"id": "bid", "label": "bid", "role": "bid",
             "path": str(ws / "bid_clean.pdf"), "file": "bid_clean.pdf",
             "sha256": "b" * 64, "pages": 5},
        ]},
        "findings": [],
        "coverage": {"documents": []},
    }
    seen = {"validate": False}

    def fake_validate(report_dir, run_id, check_sources=True):
        seen["validate"] = True
        return {"valid": True, "stale": False, "status": "ok", "reasons": []}

    fake_reports = types.SimpleNamespace(
        load_report=lambda report_dir, run_id: report,
        validate_saved_report=fake_validate,
    )
    monkeypatch.setattr(mcp_server, "_reports_module", fake_reports)
    with pytest.raises(ToolError, match="out_of_root_stored_input"):
        mcp_server.get_finding_with_config(
            config, "run-20261209T000000Z-abcdef012345", "price_limit")
    assert seen["validate"] is False


def test_canonical_modules_unavailable_is_explicit(tmp_path, monkeypatch):
    ws, rd = _workspace(tmp_path)
    config = mcp_server.McpConfig(workspace=ws.resolve(), report_dir=rd)
    monkeypatch.setattr(mcp_server, "_reports_module", None)
    monkeypatch.setattr(mcp_server, "_harness_module", None)
    with pytest.raises(ToolError, match="harness_module_unavailable"):
        mcp_server.check_bid_with_config(config, "rfp.pdf", "bid_clean.pdf")
    with pytest.raises(ToolError, match="reports_module_unavailable"):
        mcp_server.get_finding_with_config(
            config, "run-20261209T000000Z-abcdef012345", "price_limit")
