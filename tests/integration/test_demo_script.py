"""Run the demonstration script in a subprocess and check its transcript.

The demo is a user-facing artefact, so this test treats it as a black box:
it must exit cleanly and print every scenario plus its final summary. Running
it in a subprocess keeps its temporary database, environment and logging out
of the parent test process.
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "demo.py"
TIMEOUT_SECONDS = 60


def test_demo_script_completes_and_reports_all_scenarios() -> None:
    completed = subprocess.run(
        [sys.executable, str(SCRIPT)],
        cwd=SCRIPT.parents[1],
        capture_output=True,
        text=True,
        timeout=TIMEOUT_SECONDS,
        check=False,
    )

    assert completed.returncode == 0, completed.stderr
    output = completed.stdout

    for heading in (
        "Scenario 1 — Successful webhook",
        "Scenario 2 — Transient failure and retry",
        "Scenario 3 — Permanent failure and replay",
        "Scenario 4 — Stale lease recovery",
    ):
        assert heading in output

    assert "Demo status summary" in output

    # The key lifecycle states must actually appear in the transcript.
    for state in ("DONE", "DEAD", "FAILED", "ABANDONED"):
        assert state in output
