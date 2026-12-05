"""Write a data directory with the chamber code of the CURRENT checkout.

Run inside an OLD checkout to produce an upgrade fixture:
    PYTHONPATH=<old checkout> python generate_upgrade_fixture.py OUT_DIR
Values are fixed so the upgrade test can assert them.
"""
from __future__ import annotations

import json
import sys
from decimal import Decimal
from pathlib import Path

from chamber_web.domain.profile import ParsedProfile, ProfileStep
from chamber_web.hil.chamber_catalog import save_catalog
from chamber_web.hil.chamber_settings import ChamberSettings
from chamber_web.hil.lan_setting import save_allow_lan
from chamber_web.persistence.profile_folders import ProfileFolderStore
from chamber_web.persistence.profiles import ProfileStore
from chamber_web.persistence.runs import RunRecorder, RunStore
from chamber_web.security.auth import Role, SecurityStore
from tests.test_run_recording import Event, Identity, Snapshot

out = Path(sys.argv[1])
security_dir, profiles, runs = out / "security", out / "profiles", out / "runs"

security = SecurityStore(security_dir)
security.bootstrap_admin("site_admin", "StrongAdminPassword#1")
admin = security.login("site_admin", "StrongAdminPassword#1")
security.create_user(admin.session, admin.csrf, "lab_operator", "StrongOperatorPassword#2",
                     Role.OPERATOR)

save_catalog([
    ChamberSettings(chamber_type="simulator", chamber_id="demo-chamber", label="Simulator"),
    ChamberSettings(chamber_type="simulator", chamber_id="rig-b", label="Rig B"),
], security_dir / "chambers.json")
save_allow_lan(False, "site_admin", security_dir / "server_settings.json")

store = ProfileStore(profiles / "profiles.sqlite3")
step = ProfileStep(step=1, enabled=True, target_temperature_c=Decimal("40"),
                   ramp_up_c_per_min=None, ramp_down_c_per_min=None,
                   tolerance_c=Decimal("0.5"), stabilize_s=Decimal("0"),
                   dwell_s=Decimal("60"), reach_timeout_s=Decimal("600"), notes="hot soak")
header = store.create_profile("demo-chamber", ParsedProfile(steps=(step,), name="Upgrade soak"))
folders = ProfileFolderStore(profiles / "profiles.folders.sqlite3")
folder = folders.create_folder("demo-chamber", "Qualification")
folders.place_profile("demo-chamber", header.profile_id, folder.folder_id)

run_store = RunStore(runs)
recorder = RunRecorder(run_store)
run_id = "11111111-2222-4333-8444-555555555555"
recorder.prepare(Snapshot(1, run_id, "demo-chamber", Identity("demo-chamber"), 7,
                          "2026-12-01T10:00:00+00:00"))
for seq, kind, extra in ((1, "PREPARED", {}), (2, "START_INTENT", {}),
                         (3, "SETPOINT_INTENT", {"temperature_c": 40.0}),
                         (4, "STATE", {"state": "REACHING"})):
    recorder.emit(Event(run_id, "demo-chamber", seq, kind, **extra))
recorder.emit(Event(run_id, "demo-chamber", 5, "SAMPLE", state="REACHING", sample_index=1,
                    temperature_c=39.8, quality="GOOD", monotonic_elapsed_s=1.0,
                    source_sampled_at_utc="2026-12-01T10:00:01+00:00"))
recorder.emit(Event(run_id, "demo-chamber", 6, "STOP_INTENT", state="STOP_REQUESTED",
                    monotonic_elapsed_s=1.0))
recorder.emit(Event(run_id, "demo-chamber", 7, "TERMINAL", state="COMPLETED",
                    monotonic_elapsed_s=1.0))

(out / "expected.json").write_text(json.dumps({
    "profile_id": header.profile_id, "folder_id": folder.folder_id, "run_id": run_id,
}, indent=1) + "\n", encoding="utf-8")
print("fixture written to", out)
