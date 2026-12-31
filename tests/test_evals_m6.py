"""Regression tests for M6 agent evaluation harness and benchmark suites."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

from multiclaw.evals import load_scenarios, run_offline_evals


@pytest.mark.asyncio
async def test_offline_evals_all_suites_pass():
    scenarios = load_scenarios()
    suites = {item["suite"] for item in scenarios}
    assert suites == {
        "compaction_retention",
        "tool_recovery",
        "planner_dag",
        "security_boundaries",
        "rag_retrieval",
        "memory_consolidation",
    }

    report = await run_offline_evals()
    assert report.mode == "offline"
    assert report.total == len(scenarios)
    assert report.failed == 0, f"Failed eval scenarios: {[r for r in report.results if not r.passed]}"
    assert report.pass_rate == 1.0


def test_run_evals_cli_outputs_json_report(tmp_path: Path):
    out_file = tmp_path / "eval-report.json"
    proc = subprocess.run(
        [
            sys.executable,
            "scripts/run_evals.py",
            "--mode",
            "offline",
            "--output",
            str(out_file),
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    assert out_file.exists()
    data = json.loads(out_file.read_text(encoding="utf-8"))
    assert data["mode"] == "offline"
    assert data["failed"] == 0
    assert data["pass_rate"] == 1.0
    assert set(data["suites"].keys()) == {
        "compaction_retention",
        "tool_recovery",
        "planner_dag",
        "security_boundaries",
        "rag_retrieval",
        "memory_consolidation",
    }
