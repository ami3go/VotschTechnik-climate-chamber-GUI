# Multi-chamber runtime and driver-adapter plan (MC-01…MC-07)

**Status:** software implementation plan. Simulation-verifiable scope only; it does **not** authorize
physical operation of any chamber. Each physical chamber still needs its own H01 qualification (#112)
before HIL/site acceptance. Supersedes the "far-future" deferral in
[FUTURE_MULTI_CHAMBER_ARCHITECTURE.md](FUTURE_MULTI_CHAMBER_ARCHITECTURE.md) for the items below;
that document's safety decisions (stable `chamber_id`, explicit routing, per-chamber lease and
STOP scope, no shared hidden state) remain binding.

## Goal

1. One server controls **several chambers at the same time**.
2. An administrator can **add or remove a chamber at any time** without restarting the server.
3. Chambers may use **different drivers**. A missing, broken or misbehaving driver affects only the
   chamber that uses it, never the server or the other chambers.

## Starting point (verified in code, 2026-11-28)

Already per-chamber and reused unchanged:

| Layer | Evidence |
|---|---|
| G04 controller: worker thread, STOP fencing, identity check | `services/chamber_controller.py` (one instance per chamber) |
| Device lease and generations | `services/ownership.py`, lock file per `chamber_id` |
| Command routing by explicit `chamber_id` | `services/chamber_manager.py` |
| Dashboard, manual control, profile execution services | constructed per `chamber_id` |
| Run journal, profile store | rows and paths keyed by `chamber_id` |
| HIL validation (private IPv4, serial pin, envelope, modes) | `hil/physical.py`, `hil/lab_mode.py`, `hil/supervised_profile.py` |

Single-chamber bottlenecks removed by this plan:

| Bottleneck | Location |
|---|---|
| Module-level globals built once at import (`_HIL`, `_LAB`, `_SUPERVISED`, `_SUPERVISION`, services) | `main.py` |
| "v1 allows only one active controller per process" | `services/ownership.py` |
| One-entry settings file, applied only at restart | `hil/chamber_settings.py` |
| Hard-coded backend `if/else` | `adapters/registry.py` |
| One cached profile editor/execution service | `pages/profiles.py` |
| No chamber selector; pages read "the" chamber | `main.py`, `ui_pages.py`, `pages/*` |

## Work packages

| ID | Package | Main files | Acceptance (software) |
|---|---|---|---|
| MC-01 | **Driver adapter registry.** `AdapterSpec` (key, label, physical flag, factory); built-ins `simulator`, `votsch`; optional third-party adapters from the `chamber_web.adapters` entry-point group, loaded only when allow-listed by the server operator in `CHAMBER_ADAPTER_PLUGINS`. Load errors are recorded and shown, never raised. Contract check on every created backend: all `ChamberBackend` methods present; a non-physical adapter must report `simulation_only`; a physical adapter is created only with a validated `HilAuthorization`. | `adapters/registry.py` | Unit tests: built-ins, plugin allow-list, broken plugin isolated, contract violations refused |
| MC-02 | **Process cardinality.** Replace the one-controller-per-process rule with "one controller per `chamber_id`" and a bounded maximum (`CHAMBER_MAX_CHAMBERS`, default 8). | `services/ownership.py` | Two distinct chambers run in one process; same chamber twice is still refused |
| MC-03 | **Chamber runtime.** `ChamberRuntime` composes, per chamber: HIL authorization, lab/operational mode, H02 permit, manager, dashboard, manual control, profile editor/execution, independent watchdog. All existing launch-time validation functions are reused per chamber. | `composition/chamber_runtime.py` | Simulator and mocked-physical runtimes start, stop and close cleanly |
| MC-04 | **Chamber registry with live add/remove.** Thread-safe slots: `add` validates first (invalid → refused, nothing saved), then saves and connects; a connection failure leaves the chamber listed as *offline* with a retry action. `remove` refuses during an active profile run, sends STOP and requires a fresh STOPPED readback before closing. Duplicate ids, endpoints or serials are refused. The `CHAMBER_HIL_*` environment chamber is pinned (not removable from the UI). The `demo-chamber` simulator is created only on a fresh installation with nothing configured; when every configured chamber is offline (or `chambers.json` is unreadable) the server still starts with **no** substitute simulator: Dashboard/Profiles redirect to the Chambers page, which shows NO CHAMBER ONLINE with each reason, and the header/Settings/Admin show OFFLINE. | `composition/chamber_registry.py` | Add/remove/retry tests; a failing chamber does not affect a running one |
| MC-05 | **Multi-entry catalogue.** `chambers.json` (schema 1, list of chamber settings, admin-only, password-confirmed, audited). One-time migration from the legacy `chamber_settings.json`. | `hil/chamber_catalog.py` | Round trip, corrupt file fail-closed per entry, migration |
| MC-06 | **Composition root.** `main.py` builds the registry instead of globals; accessors take an explicit `chamber_id` (default: the user's selected chamber). Back-compatible accessors keep existing callers working. | `main.py`, `pages/profiles.py`, `pages/dashboard_profiles.py`, `ui_pages.py` | Full existing suite passes unchanged except intentional policy tests |
| MC-07 | **UI.** Chamber selector in the top bar (per user, server-side storage; pages bind to the chamber they were built for, so a handler never acts on a different chamber). New **Chambers** page: overview tiles (state, temperature, adapter, mode), add form with adapter choice, remove, retry, and the adapter list including unavailable plugins. | `pages/chambers.py`, `main.py` | NiceGUI user-simulation tests: add simulator at runtime, switch, command, remove |

### Follow-up packages (2026-11-29)

| ID | Package | Main files | Acceptance (software) |
|---|---|---|---|
| MC-08 | **Group runs and schedules.** Run one saved revision on 2–8 chambers, now or at a set time. All-or-nothing start (preflight every member, cancel already-started members if a later start fails); after the start members run and stop independently; explicit "Stop group" sends each chamber its own STOP. The revision is copied into each target library (deduped by SHA-256). Schedules need the user's password, open a dedicated session of the same user, are bounded by the session lifetime, re-authorize at the due time, and are cancelled by a server restart. | `composition/group_runs.py`, `pages/chambers.py` | `tests/test_group_runs.py`; UI group start/stop |
| MC-09 | **Retire the legacy single-chamber Settings form.** Settings shows a read-only summary and links to Chambers; network auto-detect moved into the Chambers Add form. The legacy file is still migrated. | `pages/chamber_config.py`, `pages/chambers.py` | `tests/test_web_chamber_discovery.py`, `tests/test_web_pages_ui.py` |

## Safety rules carried over (must not regress)

- Every chamber keeps its own G04 STOP fencing, lease, identity/serial pin and envelope. STOP and
  faults apply only to that chamber; there is no all-chambers STOP and no automatic failover.
- Adding a physical chamber at runtime applies exactly the launch-time rules (private IPv4, serial,
  envelope, person-present or lab/operational acknowledgement, LAN switch `CHAMBER_HIL_ALLOW_LAN` (default 1; 0 refuses),
  operational mode not over plain-HTTP lab networks). It is an ADMIN action with password
  re-authentication and an audit record. **Policy change:** previously physical chambers could only be
  selected at server start; review explicitly.
- Removing a chamber never kills an energized chamber silently: STOP + fresh STOPPED readback, else
  refused and the chamber stays under supervision.
- Third-party adapters are code installed by the server operator; the browser can only choose among
  registered adapter keys and can never name a module.
- The Vötsch adapter continues to use only the external Vötsch Python driver.

## Out of scope (later)

Per-chamber user permissions, persistent schedules that survive a restart, fleet alerts and
reporting, non-IPv4 (serial/USB) physical transports, simultaneous multi-chamber physical HIL
qualification. Physical qualification of each chamber remains #112 per unit.
