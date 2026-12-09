"""Feedback workflow: typed record validation and worktree preparation.

Records in these tests name only tracked synthetic fixtures. Hashes and the
known bad revision are computed from the checkout under test, so the tests
stay true after later commits move HEAD or fixtures change.
"""
from __future__ import annotations

import hashlib
import json
import pathlib
import subprocess
import sys

import pytest

ROOT = pathlib.Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "feedback" / "feedback.py"
FIXTURES = ROOT / "tests" / "fixtures"
NODE = "tests/test_cli.py::test_over_limit_price_fails_with_amounts_and_pages"


def _sha256(path: pathlib.Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _git(repo: pathlib.Path, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True, text=True, timeout=120, check=False)


def _head(repo: pathlib.Path) -> str:
    proc = _git(repo, "rev-parse", "HEAD")
    assert proc.returncode == 0, proc.stderr
    return proc.stdout.strip()


def _case() -> dict:
    return {
        "rfp": {"path": "tests/fixtures/rfp.pdf",
                "sha256": _sha256(FIXTURES / "rfp.pdf")},
        "bid": {"path": "tests/fixtures/bid_over_limit.pdf",
                "sha256": _sha256(FIXTURES / "bid_over_limit.pdf")},
        "spec": {"path": "tests/fixtures/fake_responses/over_limit.json",
                 "sha256": _sha256(
                     FIXTURES / "fake_responses" / "over_limit.json")},
    }


def _miss_record(bad_revision: str) -> dict:
    return {
        "schema_version": 1,
        "id": "fb-over-limit-001",
        "kind": "miss",
        "status": "confirmed",
        "summary": "Synthetic over-limit bid passes price_limit at the base.",
        "case": _case(),
        "expected": {
            "rule_id": "price_limit", "status": "fail",
            "reasons": ["price_exceeds_limit"],
            "pages": {"rfp": [2], "bid": [2]},
        },
        "observed": {
            "rule_id": "price_limit", "status": "pass", "reasons": [],
            "pages": {"bid": [2]},
        },
        "known_bad_revision": bad_revision,
        "verification": {"command": ["uv", "run", "--locked", "pytest", "-q", NODE]},
    }


def _false_alarm_record(bad_revision: str) -> dict:
    record = _miss_record(bad_revision)
    record["kind"] = "false_alarm"
    record["summary"] = "Synthetic clean bid fails price_limit at the base."
    record["expected"] = {
        "rule_id": "price_limit", "status": "pass", "reasons": [],
        "pages": {"bid": [2]},
    }
    record["observed"] = {
        "rule_id": "price_limit", "status": "fail",
        "reasons": ["price_exceeds_limit"], "pages": {"bid": [2]},
    }
    return record


def _write(tmp_path: pathlib.Path, record: dict, name: str = "record.json") -> pathlib.Path:
    path = tmp_path / name
    path.write_text(json.dumps(record, indent=2), encoding="utf-8")
    return path


def _run(*args: str, cwd: pathlib.Path = ROOT) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, str(SCRIPT), *args],
        capture_output=True, text=True, timeout=180, cwd=cwd, check=False)


def test_validate_accepts_confirmed_miss_record(tmp_path):
    record = _write(tmp_path, _miss_record(_head(ROOT)))
    proc = _run("validate", str(record), "--repo", str(ROOT))
    assert proc.returncode == 0, proc.stderr
    assert "valid: fb-over-limit-001 (miss, confirmed)" in proc.stdout


def test_validate_accepts_confirmed_false_alarm_record(tmp_path):
    record = _write(tmp_path, _false_alarm_record(_head(ROOT)))
    proc = _run("validate", str(record), "--repo", str(ROOT))
    assert proc.returncode == 0, proc.stderr
    assert "false_alarm" in proc.stdout


def test_validate_rejects_tampered_case_hash(tmp_path):
    record = _miss_record(_head(ROOT))
    digest = record["case"]["bid"]["sha256"]
    record["case"]["bid"]["sha256"] = ("0" if digest[0] != "0" else "1") + digest[1:]
    proc = _run("validate", str(_write(tmp_path, record)), "--repo", str(ROOT))
    assert proc.returncode == 2
    assert "case.bid.sha256" in proc.stderr


def test_validate_rejects_incoherent_kind(tmp_path):
    record = _miss_record(_head(ROOT))
    record["observed"]["status"] = "fail"
    record["observed"]["reasons"] = ["price_exceeds_limit"]
    proc = _run("validate", str(_write(tmp_path, record)), "--repo", str(ROOT))
    assert proc.returncode == 2
    assert "kind miss" in proc.stderr


def _break_abs_path(record: dict) -> None:
    record["summary"] = "Bid at /home/operator/private/bid.pdf passed price_limit here."


def _break_private_case_path(record: dict) -> None:
    record["case"]["bid"]["path"] = "../private-inputs/bid.pdf"


def _break_shell_command(record: dict) -> None:
    record["verification"]["command"].append(";rm")


def _break_extra_field(record: dict) -> None:
    record["private_file"] = "bid.pdf"


def _break_short_revision(record: dict) -> None:
    record["known_bad_revision"] = record["known_bad_revision"][:12]


def _break_unconfirmed(record: dict) -> None:
    record["status"] = "reported"


@pytest.mark.parametrize(
    "break_record,needle",
    [
        (_break_abs_path, "summary"),
        (_break_private_case_path, "case.bid.path"),
        (_break_shell_command, "unsafe or unsupported"),
        (_break_extra_field, "unexpected field"),
        (_break_short_revision, "known_bad_revision"),
        (_break_unconfirmed, "status: must be confirmed"),
    ],
    ids=["absolute-path-summary", "private-case-path", "shell-token",
         "extra-field", "short-revision", "unconfirmed"],
)
def test_validate_rejects_unsafe_or_unconfirmed_records(
        tmp_path, break_record, needle):
    record = _miss_record(_head(ROOT))
    break_record(record)
    proc = _run("validate", str(_write(tmp_path, record)), "--repo", str(ROOT))
    assert proc.returncode == 2, proc.stdout
    assert needle in proc.stderr


def test_hash_command_emits_case_hashes_for_filling_a_record():
    proc = _run(
        "hash", "--repo", str(ROOT),
        "--rfp", "tests/fixtures/rfp.pdf",
        "--bid", "tests/fixtures/bid_over_limit.pdf",
        "--spec", "tests/fixtures/fake_responses/over_limit.json")
    assert proc.returncode == 0, proc.stderr
    case = json.loads(proc.stdout)["case"]
    assert case["bid"]["sha256"] == _sha256(FIXTURES / "bid_over_limit.pdf")
    assert case["spec"]["path"] == "tests/fixtures/fake_responses/over_limit.json"


def test_prepare_without_execute_creates_nothing(tmp_path):
    worktrees = tmp_path / "worktrees"
    worktrees.mkdir()
    record = _write(tmp_path, _miss_record(_head(ROOT)))
    proc = _run("prepare", str(record), "--repo", str(ROOT),
                "--worktrees-dir", str(worktrees))
    assert proc.returncode == 0, proc.stderr
    assert not (worktrees / "fb-over-limit-001").exists()
    assert "created: no" in proc.stdout
    assert "worktree add -b bidgate/feedback-fb-over-limit-001" in proc.stdout
    assert "opencode/muse-ember-1.1-free#max" in proc.stdout
    prompt = proc.stdout.split("--- OpenCode prompt ---\n", 1)[1]
    first_line = prompt.splitlines()[0]
    assert first_line.endswith(
        "/pstack/skills/poteto-mode/worker.md before anything else.")
    assert "Do not push. Do not merge." in prompt
    assert "uv run --locked pytest -q " + NODE in prompt or NODE in prompt

    prompt_out = tmp_path / "prompt.txt"
    again = _run("prepare", str(record), "--repo", str(ROOT),
                 "--worktrees-dir", str(worktrees),
                 "--prompt-out", str(prompt_out))
    assert again.returncode == 0, again.stderr
    assert prompt_out.read_text(encoding="utf-8").startswith(
        first_line.split(" before ")[0] + " before anything else.")
    refused = _run("prepare", str(record), "--repo", str(ROOT),
                   "--worktrees-dir", str(worktrees),
                   "--prompt-out", str(prompt_out))
    assert refused.returncode == 2
    assert "prompt file already exists" in refused.stderr
    assert not (worktrees / "fb-over-limit-001").exists()


def test_prepare_execute_in_disposable_clone_creates_isolated_worktree(tmp_path):
    clone = tmp_path / "clone"
    proc = subprocess.run(
        ["git", "clone", "--quiet", str(ROOT), str(clone)],
        capture_output=True, text=True, timeout=180, check=False)
    assert proc.returncode == 0, proc.stderr
    bad_revision = _head(clone)

    record = _write(tmp_path, _miss_record(bad_revision))
    check = _run("validate", str(record), "--repo", str(clone))
    assert check.returncode == 0, check.stderr

    worktrees = tmp_path / "worktrees"
    worktrees.mkdir()
    prompt_out = tmp_path / "prompt.txt"
    proc = _run("prepare", str(record), "--repo", str(clone),
                "--worktrees-dir", str(worktrees), "--execute",
                "--prompt-out", str(prompt_out))
    assert proc.returncode == 0, proc.stderr
    assert "created: yes" in proc.stdout

    worktree = worktrees / "fb-over-limit-001"
    assert worktree.is_dir()
    assert (worktree / "AGENTS.md").is_file()
    branch = _git(worktree, "branch", "--show-current")
    assert branch.stdout.strip() == "bidgate/feedback-fb-over-limit-001"
    assert _head(worktree) == bad_revision
    upstream = _git(worktree, "rev-parse", "--abbrev-ref",
                    "--symbolic-full-name", "@{upstream}")
    assert upstream.returncode != 0

    prompt = prompt_out.read_text(encoding="utf-8")
    first_line = prompt.splitlines()[0]
    worker = pathlib.Path(first_line.removeprefix("Read ").split(" before ")[0])
    assert worker.is_file()
    assert "scripts/feedback/feedback.py" not in prompt


def test_prepare_execute_refuses_an_existing_destination(tmp_path):
    worktrees = tmp_path / "worktrees"
    dest = worktrees / "fb-over-limit-001"
    dest.mkdir(parents=True)
    record = _write(tmp_path, _miss_record(_head(ROOT)))
    proc = _run("prepare", str(record), "--repo", str(ROOT),
                "--worktrees-dir", str(worktrees), "--execute")
    assert proc.returncode == 2
    assert "already exists" in proc.stderr
    assert not (dest / ".git").exists()


def test_every_tracked_feedback_record_validates():
    records_dir = ROOT / "scripts" / "feedback" / "records"
    if not records_dir.is_dir():
        pytest.skip("no tracked feedback records yet")
    for record_path in sorted(records_dir.glob("*.json")):
        proc = _run("validate", str(record_path), "--repo", str(ROOT))
        assert proc.returncode == 0, f"{record_path}: {proc.stderr}"


def test_feedback_doc_names_the_commands_operators_run():
    doc = (ROOT / "docs" / "feedback.md").read_text(encoding="utf-8")
    assert "scripts/feedback/feedback.py validate" in doc
    assert "scripts/feedback/feedback.py prepare" in doc
    assert "--execute" in doc
    assert "opencode/muse-ember-1.1-free#max" in doc
    assert "Do not push" not in doc  # wording lives in the printed prompt
    assert "不推送" in doc
