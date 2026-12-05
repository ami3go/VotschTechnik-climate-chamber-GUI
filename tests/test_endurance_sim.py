"""Keep scripts/endurance_sim.py working; the long run is a scheduled CI job."""
from __future__ import annotations

import json

from scripts import endurance_sim


def test_short_endurance_run_passes_and_writes_evidence(tmp_path):
    result = endurance_sim.main(["--duration-s", "8", "--sample-s", "2",
                                 "--evidence", str(tmp_path)])
    summary = json.loads((tmp_path / "endurance-summary.json").read_text(encoding="utf-8"))
    assert result == 0, summary["failures"]
    assert summary["result"] == "PASS"
    assert summary["runs"] >= 3
    assert len(summary["samples"]) >= 2
