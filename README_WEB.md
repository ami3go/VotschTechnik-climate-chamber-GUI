# NiceGUI climate chamber — web application

The dashboard now obtains **read-only server-owned telemetry** through
`DashboardService → ChamberManager(chamber_id) → ChamberBackend`. The server
starts a single hard-coded Fake backend; browser refreshes and disconnections
do not destroy the backend or its bounded (1,500-point) in-memory graph data.
Backend polling runs independently of browser clients, in worker threads,
and failed/stale reads show **UNKNOWN/unverified** rather than the last
measured value. The domain/manager are manufacturer-neutral.

**Simulation is the default; physical manual control is explicit opt-in.**
Automated physical HIL **test** entrypoints require the operator-issued
24-hour PIN described below. The legacy H02 supervised *runtime* still uses
its signed permit. The external Vötsch driver is imported only by the
`VotschBackend` adapter; G04 fencing and server-side authorization guard
every command.

Profiles are persisted server-side with immutable revisions (G03-C) and can
be run from the browser in simulation through the server-owned profile
runner. Run History reads recorded G07 run journals; the Logs page shows
events while G07/G08-audit integration remains partially pending. Recorded
run data is not the live chart cache.

Current release state and blockers: [readiness findings
ledger](docs/READINESS_FINDINGS.md); ordered remaining milestones:
[development task plan](docs/REMAINING_DEVELOPMENT_TASKS.md).

## Automatic environment setup (Windows / Linux)

Prerequisites: Python 3.10+ (CI-tested on 3.10 and 3.12), Git, and internet
access for downloads. The script detects Windows or Linux, creates/reuses
`.venv`, installs the web app and pinned external Vötsch driver, and runs
`pip check`. Installing the driver **does not enable physical hardware I/O**.

Windows PowerShell:

```powershell
py -3.12 setup_environment.py
.venv\Scripts\python.exe main.py
```

Linux:

```bash
python3 setup_environment.py
.venv/bin/python main.py
```

Open http://127.0.0.1:8080. The development app binds to loopback only.

Optional script arguments:

- `--with-tests`: install pinned pytest, pytest-asyncio, ruff and Playwright.
- `--with-tests --browser`: also download Chromium for browser tests. On Linux,
  required system browser libraries must be present or installed separately.
- `--no-driver`: built-in in-memory simulator only; disables both Vötsch adapters because the Docker simulator uses the Python driver.
- `--run`: launch the local simulated GUI after dependency installation.
- `--venv PATH`: choose a custom venv; a non-venv directory is never overwritten.
- `--recreate`: delete and rebuild the venv (refused unless it contains `pyvenv.cfg`).

Rerunning the script reuses the virtual environment. Run
`python setup_environment.py --help` for options. This source installation
requires network access for first-time downloads; use the separate
[offline Windows bundle](README_OFFLINE_WINDOWS.md) for offline deployment.

### Driver discovery says "Update external Vötsch driver" after setup

The setup script now verifies **both** the driver's
`VotschTechnikClimateChamber.discovery` API and its exact pinned Git
revision in `.venv`. If the installed driver is stale, setup attempts one
forced reinstall and fails explicitly if verification still fails.

From the **GUI repository root**, run:

```text
python setup_environment.py --check-driver
```

This is a read-only, offline check: no chamber or network connection.
It prints the verified driver commit, Python interpreter path, and import
location. Always **stop the old server process** and launch with the same
virtualenv Python displayed after `setup_environment.py`:

- Windows PowerShell: `.\\.venv\\Scripts\\python.exe main.py`
- Linux: `.venv/bin/python main.py`

Running plain `python main.py` may use system Python (without the driver).
If the server is a **Windows frozen executable**, changing `.venv` does
not change that executable: rebuild/reinstall the offline bundle with its
pinned driver and restart the frozen server. The frozen build's self-test
now checks the discovery submodule, not just the package root.


## Supervised physical HIL (one Vötsch chamber)

Physical I/O is disabled by default. Only a server started with a **complete**
set of the variables below drives the real chamber; any missing or invalid
value refuses to start. Nothing can be selected from the browser.

```bash
CHAMBER_HIL_ADDRESS=192.168.0.11            # private IPv4 literal
CHAMBER_HIL_EXPECTED_SERIAL=58566207770010  # checked at connect and on every read
CHAMBER_HIL_TEMP_MIN_C=20                   # software envelope, span <= 30 °C
CHAMBER_HIL_TEMP_MAX_C=30
CHAMBER_HIL_ACK=SUPERVISED-PHYSICAL-HIL     # a person is present at the chamber
python main.py
```

Physical HIL is loopback by default (a narrowly configured TLS LAN opt-in also exists) and needs the external
driver (`requirements-hardware.txt`). The Vötsch setpoint readback ramps at the
chamber gradient, so **Set Target** is confirmed only after the ramp settles.
Profile execution remains simulation-only. Web STOP is not an emergency stop;
the chamber's own controls and emergency stop remain primary.

### Real-hardware tests (opt-in, 24-hour operator PIN)

**Current agent test authorization:** [HIL PIN runbook](docs/HIL_PIN_RUNBOOK.md).
An operator issues the eight-digit PIN interactively with
`bash scripts/hil_pin.sh setup` (or rotates it with `reset`). The old
H02 signed-permit/witness package is **not** required by the physical
pytest test harness. Identity, envelope, controller STOP checks and
exclusive bench ownership remain mandatory. The signed-permit path in
the legacy H02 *application runtime* has not been removed.

`tests/hardware/` holds acceptance tests that drive the physical chamber. They
are always collected but **skipped** unless the complete `CHAMBER_HIL_*`
configuration above is set **and** `CHAMBER_HIL_RUN_TESTS=1`; an additional
fresh local operator PIN is mandatory when tests are enabled. Invalid/expired
PINs abort before touching hardware. CI never runs them.

```bash
export CHAMBER_HIL_ADDRESS=192.168.0.11 CHAMBER_HIL_EXPECTED_SERIAL=58566207770010 \
       CHAMBER_HIL_TEMP_MIN_C=20 CHAMBER_HIL_TEMP_MAX_C=30 CHAMBER_HIL_ACK=SUPERVISED-PHYSICAL-HIL
bash scripts/hil_pin.sh run -- env CHAMBER_HIL_RUN_TESTS=1 CHAMBER_HIL_EVIDENCE_DIR=hil-evidence \
    python -m pytest -v tests/hardware --junitxml=hil-evidence/junit.xml
```

Coverage, read-only first: identity/serial/gradients; telemetry freshness and
latency; out-of-envelope targets never written; commands without the operator
lease refused; ramped setpoint round trip; START → RUNNING → verified STOP;
**STOP during a running setpoint ramp**; and claim/set/start/stop through the
real NiceGUI server in Chromium. Before the first test the chamber must be
STOPPED inside the envelope; every test ends with STOP; at the end STOP is
re-checked and the original setpoint restored over an independent connection.
The tests share the real device lock, so they refuse to run while a HIL web
server is connected. Tunables: `CHAMBER_HIL_TEST_STEP_C` (default 1.0),
`CHAMBER_HIL_TEST_RUN_S` (20), `CHAMBER_HIL_TEST_PORT` (8095).

### Soak / endurance run

```bash
bash scripts/hil_pin.sh run -- python scripts/hil_soak.py --evidence hil-soak
bash scripts/hil_pin.sh run -- python scripts/hil_soak.py --evidence hil-soak --plan 25:1800 --restart 24:60
```

Runs locally (no internet) through the same G04/G08/G05 services as the web
server, logging every 5 s to `samples.jsonl`/`timeline.jsonl` and writing
`summary.json`. A watchdog STOPs and aborts on any error, serial change,
non-GOOD telemetry for more than 15 s, measured temperature beyond the
envelope ±3 °C, SIGINT/SIGTERM or the `--deadline` (default 40 min).

## Verification

```bash
python -m unittest discover -s tests -p "test_chamber_*.py" -v
python -m unittest discover -s tests -p "test_web_*.py" -v
python -m pytest -q tests/test_web_ui.py
```

Sequential Fake, alternative-vendor test stub and injected Vötsch-mock
tests cover the same read-only service. They run in separate single-chamber
instances and do not certify any physical hardware. Production Vötsch
connections remain blocked by the G01 adapter.

## Windows packaging (W01/W02)

The separate [Windows guide](README_OFFLINE_WINDOWS.md) documents the Windows
launcher and simulated NiceGUI offline ZIP build. The bundle has a pinned
external Vötsch dependency (unless explicitly built in simulation-only mode),
but the service selects **FakeBackend only** and real hardware I/O stays
disabled. The W02 signed offline-release foundation merged 2026-10-15
(simulation-only, [release NO-GO](docs/W02_OFFLINE_RELEASE.md)); clean
air-gapped Windows certification, site-pinned publisher keys and the full
transitive hash lock remain release-blocking W02 tasks.
