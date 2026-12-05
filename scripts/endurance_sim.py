"""Simulated endurance run: does the server composition degrade over hours?

Runs the real services on the simulator for ``--duration-s``: back-to-back
profile runs through ProfileExecutionService with the G07 run journal,
dashboard polling on its own event loop, and operator page reads. Every
``--sample-s`` it records process memory (RSS), thread count, open file
descriptors (Linux) and journal size. After a warm-up, it fails if threads
or file descriptors keep growing, or memory grows beyond ``--max-rss-growth-mb``.

No hardware, no network, no PIN. Long runs belong in a scheduled CI job:

    python scripts/endurance_sim.py --duration-s 3600 --evidence endurance-evidence
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
import tempfile
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from chamber_web.adapters.fake import FakeBackend  # noqa: E402
from chamber_web.domain.config import ChamberConfig  # noqa: E402
from chamber_web.execution.profile_runner import TERMINAL, RunParameters, RunState  # noqa: E402
from chamber_web.persistence.profiles import ProfileStore  # noqa: E402
from chamber_web.security.auth import Role, SecurityStore  # noqa: E402
from chamber_web.security.guards import AuthorizedChamber  # noqa: E402
from chamber_web.services.chamber_manager import ChamberManager  # noqa: E402
from chamber_web.services.dashboard import DashboardService  # noqa: E402
from chamber_web.services.manual_control import ManualControlService  # noqa: E402
from chamber_web.services.profile_editor import ProfileEditorService  # noqa: E402
from chamber_web.services.profile_execution import ProfileExecutionService  # noqa: E402
from chamber_web.services.profile_runtime import ProfileRunRuntime  # noqa: E402

CHAMBER = "endurance-sim"
PASSWORD = "EnduranceSecret#123"


def rss_mb() -> float:
    """Current resident memory of this process in MB."""
    if os.name == "nt":
        import ctypes
        from ctypes import wintypes

        class Counters(ctypes.Structure):
            _fields_ = [("cb", wintypes.DWORD), ("PageFaultCount", wintypes.DWORD),
                        ("PeakWorkingSetSize", ctypes.c_size_t),
                        ("WorkingSetSize", ctypes.c_size_t),
                        ("QuotaPeakPagedPoolUsage", ctypes.c_size_t),
                        ("QuotaPagedPoolUsage", ctypes.c_size_t),
                        ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
                        ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
                        ("PagefileUsage", ctypes.c_size_t),
                        ("PeakPagefileUsage", ctypes.c_size_t)]

        counters = Counters()
        counters.cb = ctypes.sizeof(Counters)
        psapi = ctypes.WinDLL("psapi")
        psapi.GetProcessMemoryInfo.argtypes = [wintypes.HANDLE, ctypes.POINTER(Counters),
                                               wintypes.DWORD]
        handle = ctypes.windll.kernel32.GetCurrentProcess()
        if not psapi.GetProcessMemoryInfo(handle, ctypes.byref(counters), counters.cb):
            raise OSError("GetProcessMemoryInfo failed")
        return counters.WorkingSetSize / 1e6
    try:  # Linux: current resident set size
        with open("/proc/self/statm", encoding="ascii") as stream:
            pages = int(stream.read().split()[1])
        return pages * os.sysconf("SC_PAGE_SIZE") / 1e6
    except (OSError, ValueError, AttributeError):
        import resource  # macOS: peak RSS in bytes
        return resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1e6


def open_fds() -> int | None:
    try:
        return len(os.listdir("/proc/self/fd"))
    except OSError:
        return None


def directory_mb(path: Path) -> float:
    return sum(p.stat().st_size for p in path.rglob("*") if p.is_file()) / 1e6


def run(duration_s: float, sample_s: float, max_rss_growth_mb: float,
        evidence: Path | None) -> int:
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        security = SecurityStore(root / "security")
        security.bootstrap_admin("endurance_admin", "StrongAdminPassword#1")
        admin = security.login("endurance_admin", "StrongAdminPassword#1")
        security.create_user(admin.session, admin.csrf, "endurance_op", PASSWORD, Role.OPERATOR)
        operator = security.login("endurance_op", PASSWORD)
        manager = ChamberManager([ChamberConfig(CHAMBER, "fake")],
                                 backend_factory=lambda cfg, **_: FakeBackend(cfg.chamber_id),
                                 lease_directory=root / "leases")
        manager.connect(CHAMBER)
        dashboard = DashboardService(manager, CHAMBER)
        manual = ManualControlService(manager, dashboard, AuthorizedChamber(manager, security),
                                      security, CHAMBER)
        store = ProfileStore(root / "profiles.sqlite3")
        editor = ProfileEditorService(store, CHAMBER)
        profile = editor.save(editor.edit_step(editor.new_draft(), 0, "dwell_s", "1"))
        journal = ProfileRunRuntime(root / "runs")
        service = ProfileExecutionService(
            manager, store, security, CHAMBER, simulation=True,
            sink_factory=journal.sink_factory, start_blocker=journal.start_blocker,
            parameters=RunParameters(poll_s=0.05, max_gap_s=2, max_age_s=2))

        stop = threading.Event()
        errors: list[str] = []

        def poller():  # the server polls from ONE event loop
            async def loop():
                while not stop.is_set():
                    await dashboard.poll_once()
                    await asyncio.sleep(0.2)
            try:
                asyncio.run(loop())
            except Exception as exc:  # noqa: BLE001
                errors.append(f"poller: {type(exc).__name__}: {exc}")

        polling = threading.Thread(target=poller, name="dashboard-poller")
        polling.start()
        samples: list[dict] = []
        runs = 0
        started = time.monotonic()
        next_sample = started
        try:
            while time.monotonic() - started < duration_s and not errors:
                service.start(operator.session, operator.csrf, profile.profile_id, 1)
                deadline = time.monotonic() + 60
                state = None
                while time.monotonic() < deadline:
                    state = service.runner.advance()
                    manual.view(operator.session, CHAMBER)  # an open browser page
                    if state in TERMINAL:
                        break
                    time.sleep(0.05)
                if state is not RunState.COMPLETED:
                    errors.append(f"run {runs + 1} ended {state}: {service.runner.reason}")
                    break
                runs += 1
                if time.monotonic() >= next_sample:
                    samples.append({
                        "t_s": round(time.monotonic() - started, 1), "runs": runs,
                        "rss_mb": round(rss_mb(), 1), "threads": threading.active_count(),
                        "fds": open_fds(), "journal_mb": round(directory_mb(root / "runs"), 2),
                    })
                    print(json.dumps(samples[-1]), flush=True)
                    next_sample += sample_s
        finally:
            stop.set()
            polling.join(10)
            asyncio.run(dashboard.close())
            manager.disconnect(CHAMBER)

    failures = list(errors)
    warm = [s for s in samples if s["t_s"] >= duration_s * 0.2] or samples
    if len(warm) >= 2:
        first, last = warm[0], warm[-1]
        if last["threads"] - first["threads"] > 3:
            failures.append(f"threads grew {first['threads']} -> {last['threads']}")
        if first["fds"] is not None and last["fds"] - first["fds"] > 10:
            failures.append(f"open files grew {first['fds']} -> {last['fds']}")
        if last["rss_mb"] - first["rss_mb"] > max_rss_growth_mb:
            failures.append(f"memory grew {first['rss_mb']} -> {last['rss_mb']} MB")
    else:
        failures.append("too few samples; increase --duration-s or lower --sample-s")
    summary = {"duration_s": duration_s, "runs": runs, "samples": samples,
               "failures": failures, "result": "FAIL" if failures else "PASS"}
    if evidence is not None:
        evidence.mkdir(parents=True, exist_ok=True)
        (evidence / "endurance-summary.json").write_text(
            json.dumps(summary, indent=1) + "\n", encoding="utf-8")
    print(f"ENDURANCE {summary['result']}: {runs} profile runs in {duration_s:g} s"
          + ("" if not failures else "; " + "; ".join(failures)), flush=True)
    return 1 if failures else 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--duration-s", type=float, default=600.0)
    parser.add_argument("--sample-s", type=float, default=30.0)
    parser.add_argument("--max-rss-growth-mb", type=float, default=50.0)
    parser.add_argument("--evidence", type=Path)
    args = parser.parse_args(argv)
    return run(args.duration_s, args.sample_s, args.max_rss_growth_mb, args.evidence)


if __name__ == "__main__":
    raise SystemExit(main())
