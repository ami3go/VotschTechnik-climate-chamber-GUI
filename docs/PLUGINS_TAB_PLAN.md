# Plugins tab — plan

Status: groundwork and Step 1 done; Phases 1–3 planned (2026-11-29). Builds on the MC-01 adapter registry
(`chamber_web/adapters/registry.py`, `docs/CHAMBER_DRIVER_ADAPTERS.md`).

## Goal

An administrator page, **Plugins** (`/plugins`), to see and manage chamber
driver adapters, so a driver can be updated without changing GUI code. The
GUI keeps its rules: the browser can choose only registered keys and never
names a module, and a broken plugin affects only the chambers that use it.

## Groundwork (done on branch `driver-as-pluggings`)

- Generic code no longer checks for the literal `"votsch"`. Manual control
  (`services/manual_control.py`) and dashboard identity
  (`ui_state.project_chamber_identity`) now compare the reported identity to
  the backend id of the chamber's **configured** adapter. A spoofed id or
  serial is still refused (tests in `test_multi_chamber.py` and
  `test_web_views.py`).
- `AdapterSpec.discover` is an optional read-only discovery hook. Only
  hardware adapters may offer one, and plugins keep theirs.
  `AdapterRegistry.discover()` tags each result with its adapter key, so the
  Chambers page preselects the right driver.
- These stay Vötsch-only on purpose: the legacy H02 signed-permit path
  (`hil/profile_admission.py`, the supervised branch of
  `execution/profile_runner.py`) and the W02 frozen-bundle self-tests. The
  permit binds the Vötsch driver commit, and changing that needs its own
  admission work and tests (see AGENTS.md).

## Phase 1 — read-only tab (software only, low risk)

- Add a nav item `("extension", "Plugins", "/plugins")` in `ui_pages.NAV_ITEMS`
  that only ADMIN can see. Move `_render_adapters` out of
  `pages/chambers.py` into a new `pages/plugins.py`. The Chambers page keeps
  a link to it.
- One card per adapter:
  - key, label, kind (hardware/simulation) and source (built-in/plugin)
  - distribution name, version and **VCS commit**, read through
    `importlib.metadata` (`EntryPoint.dist`, `direct_url.json`). Store these
    on the spec as new optional fields `package`, `version` and `commit`.
  - status: loaded, or unavailable with the error
  - whether it offers discovery
  - which chambers use it, and whether they are online
- Show the allow-list and where it came from (`CHAMBER_ADAPTER_PLUGINS`).
- Show entry points that are installed but not allow-listed as
  "installed, disabled". Their metadata is read **without importing** them.
- Tests: registry metadata capture (fake `EntryPoint`), the page renders for
  ADMIN, and OPERATOR/VIEWER are denied.

## Phase 2 — enable / disable (software only)

- Keep the allow-list in a server-side file under the security directory,
  written atomically and capped in size, like `chamber_settings`. If the
  environment variable is set, it overrides the file and the UI switches go
  read-only with an explanation.
- Every change requires an ADMIN session, the administrator password, CSRF
  protection, and an audit entry (`plugin.enable` / `plugin.disable`).
- A change **takes effect after a server restart**. Python cannot safely
  unload a module, so there is no hot reload. The page shows "restart
  required".
- Refuse to disable a driver while a catalogued chamber uses it. The
  operator removes that chamber first, which already requires a verified
  STOP.

## Phase 3 — update a driver from the tab

Decisions (2026-11-29): drivers are updated **from the Plugins tab**, and
every update **must pass a compatibility test before it is activated**. A
hardware driver that changed is **blocked from physical use** until H01 is
re-run on each chamber that uses it.

### 3a. Upload and verify (ADMIN, password, CSRF, audited)

- Upload a wheel (`.whl`, size-capped). The page never downloads from PyPI
  or the internet.
- **Signature required:** a detached Ed25519 signature from a trusted
  publisher key, reusing the W02 signing scheme. A hash the admin pastes
  would only prove the file matches itself, so a hash alone is not enough.
  Without a valid signature, the update is refused.
- Read the wheel's metadata without importing it. The package must expose
  exactly the entry points it replaces: same key and same kind (hardware vs
  simulation). A new version must be higher than the active one, unless the
  admin explicitly chooses a rollback.

### 3b. Compatibility test (automatic, software only, before activation)

- Install with `--no-deps` into a **staging** folder
  (`<state>/plugins/staging/<package>-<version>`), never into the live
  environment.
- In a **separate subprocess** with a hard timeout, and with the staging
  folder first on `sys.path`, run the following. No hardware is touched;
  network access is denied by contract and every call has a timeout.
  1. Load the entry point and validate the `AdapterSpec`. Check
     `host_api`: plugins declare the adapter API version they target, and
     the host refuses a mismatch (`ADAPTER_API_VERSION = 1`).
  2. Check the backend class against the full port (`BACKEND_METHODS`) and
     the `simulation_only` / `physical_authorized` declarations.
  3. Run the plugin's own offline test, `AdapterSpec.self_test()`. Hardware
     plugins **must** provide one. Vötsch runs `VotschBackend` against its
     mock driver: STOP, setpoint, ramp mapping, refusal of a wrong serial,
     and `verify_bundled_driver_import`.
  4. Run the host's generic conformance suite against the plugin, using the
     same checks as `AdapterRegistry.create`.
- The full report (PASS/FAIL, versions, output) goes into the audit log and
  is shown on the card. **On FAIL, nothing is activated.**

### 3c. Activate (takes effect on restart)

- Allowed only after a PASS, and only while no chamber using that driver
  has an active profile run.
- Activation atomically points `<state>/plugins/active/<key>` at the staged
  version. The previous version is kept for a one-click **rollback**, which
  goes through the same compatibility test.
- The registry loads active staged versions ahead of bundled ones, and the
  card shows the source `updated plugin`.
- A server restart is required. The page says so. There is no hot reload.

### 3d. Physical requalification gate (hardware drivers)

- Each physical catalogue entry stores `qualified_with`: adapter
  package/version and driver commit, set when H01 passes.
- At start-up, a physical chamber whose active adapter or driver differs
  from `qualified_with` is built **blocked**:
  - it shows "Driver updated: H01 requalification required";
  - manual control, profile runs and group runs are refused;
  - STOP stays available.
- The block is lifted only by an H01 PASS recorded through the PIN-gated
  runbook (`scripts/hil_pin.sh run -- …`). The evidence records the chamber
  serial, adapter version and driver commit (extend `hil/commits.py`). The
  tab never runs physical tests and never lifts the block itself.

### Frozen W02 bundle

A frozen executable cannot `pip install` into itself. Updates load
signature-verified wheels from `<state>/plugins/active`, the same staged
folder, through the same compatibility test. The bundled copy remains the
fallback. This must be reviewed against the W02 closure-manifest rules
before it is enabled. Until then, uploads are disabled on frozen builds.

## Step 1 — Vötsch adapter moved to `plugins/votsch` (done on this branch)

- The adapter is now the package `chamber-adapter-votsch` in `plugins/votsch`
  (entry point `votsch`, with `discover`). The registry loads it as a
  **bundled plugin** (`BUNDLED_PLUGINS`) through the same isolated path as
  third-party plugins, with no allow-list needed. An installed newer copy
  takes precedence over the bundled one.
- `chamber_web/adapters/votsch.py` is a compatibility alias (the same module
  object), so `bootstrap.py`, the Windows self-tests and existing tests are
  unchanged. The W02 freeze adds `--paths plugins/votsch` plus hidden imports.
  **The Windows build has not been run.**
- Still to do: retire the alias and the legacy `make_backend` path. Phase 1
  shows the `bundled plugin` / `installed plugin` source and the version.

## Decisions

1. The Vötsch adapter lives in this repo under `plugins/`.
2. A hardware driver update is blocked from physical use until H01 passes
   again (3d). Every update passes a compatibility test before activation
   (3b).
3. Driver updates are uploaded from the Plugins tab (3a–3c).

## Open question

- Frozen W02 bundles: should uploads be allowed after the closure-manifest
  review, or should frozen deployments always update by rebuilding the
  bundle?
