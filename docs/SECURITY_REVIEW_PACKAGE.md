# Security review package (for the independent G08 review)

**Purpose.** The independent security review is a release gate that only an
independent person can close (`CHAMBER_EXECUTION_TRACKER.md`, R01). This
document is what that reviewer should receive: scope, where the security
relevant code is, what has already been checked and how, what the owner has
accepted, and the questions a reviewer should answer. The author's own
self-review (section 4) is **not** that review.

Reviewed revision: tag `v1.0.0rc1` (`dc9cf7f`). Rebuild and run instructions:
section 7.

## 1. System and trust boundaries

```
 browser ── HTTP(S) ──▶ NiceGUI server (this repo) ── external Python driver ──▶ Vötsch chamber
 (Admin / Operator /     loopback by default;         the ONLY instrument           (TCP/IP, pinned
  Viewer, cookie +       LAN only with TLS, Host/     transport                      serial + envelope)
  CSRF token)            Origin and client-CIDR rules
```

- **Roles:** Administrator, Operator, Viewer. Mutations require an
  authenticated session, a CSRF token and a role permission, checked on the
  server (`security/guards.py`), not by hiding controls.
- **Credential store:** SQLite `security.sqlite3` (scrypt password and PIN
  hashes, sessions, HMAC-chained audit log) plus key files (`audit_hmac_key`,
  `nicegui_cookie_secret`, `backup_signing_key`) in one private directory.
- **Chamber safety layer:** one controller per chamber with STOP fencing,
  operator lease and verified readback (`services/chamber_controller.py`).
- **Plugins:** driver adapters load only from an operator allow-list
  (`CHAMBER_ADAPTER_PLUGINS`); the Plugins page checks for updates over HTTPS and
  never installs anything.
- **HIL operator PIN** (`hil/pin.py`, `scripts/hil_pin.sh`) authorizes automated
  *test tooling* on a bench computer. It is not a runtime login.
- **Out of scope:** chamber firmware, the operating system, certificate
  issuance, physical safety devices (the web STOP is not an emergency stop).

## 2. Where to look

| Area | Files (lines) | Tests |
| --- | --- | --- |
| Accounts, sessions, lockout, audit chain | `security/auth.py` (896), `audit_integrity.py` (165), `account_ops.py` (268), `bootstrap.py` (161) | `test_security_core.py`, `test_security_full.py`, `test_security_profiles.py`, `test_security_factory_credentials.py`, `test_security_credential_reset.py` |
| Authorization, CSRF, ownership | `security/guards.py` (393), `security/nicegui.py` (237) | `test_security_core.py`, `test_h01_full_stack.py`, `test_manual_control.py` |
| Transport: Host/Origin, client CIDR, TLS, headers | `security/http.py` (141), `security/deployment.py` (227) | `test_security_full.py`, `test_h01_web_transport.py`, `test_h01_browser_e2e.py` |
| Credential directories | `security/paths.py`, `security/private_dir.py` (182) | `test_private_dir.py`; Windows run in `windows_bundle_qa.ps1` |
| Backup and restore | `security/backup.py` (196), `persistence/data_backup.py` | `test_data_backup.py`, `test_upgrade_from_previous.py` |
| Chamber safety and physical admission | `services/chamber_controller.py` (756), `services/manual_control.py` (544), `hil/physical.py`, `hil/lab_mode.py`, `hil/pin.py` (234) | `test_chamber_controller.py`, `test_manual_control.py`, `test_lab_mode.py`, `test_hil_pin.py`, `test_h01_*`, `test_h02_*` |
| Multi-chamber registry and plugins | `composition/chamber_registry.py` (523), `adapters/registry.py` (410), `plugin_updates.py` (221) | `test_multi_chamber.py`, `test_plugins_page.py` |
| Offline maintenance CLI | `maintenance.py` (135) | `test_data_backup.py`, `test_security_credential_reset.py` |
| Release signing and update verification | `scripts/w02_release.py`, `scripts/w02_target_verifier.py` | `test_w02_release.py`, `test_w02_closure.py` |

Earlier reviews and contracts: `G08_SECURITY_REVIEW.md`, `G08_FULL_SECURITY.md`,
`G08_REMAINING_WORK.md`, `W02_SECURITY_REVIEW.md`, `FACTORY_CREDENTIALS.md`,
`CREDENTIAL_RESET.md`, `HIL_PIN_RUNBOOK.md`.

## 3. Owner-accepted risks (not open findings; the reviewer may still comment)

- New physical chambers run profiles in isolated-lab admission **without an
  independent watchdog process** (the chamber's own limits and emergency stop are
  the primary safety layer).
- Physical chambers over a LAN server are **allowed by default**
  (`CHAMBER_HIL_ALLOW_LAN`); an administrator switch and an environment lock exist.
- The **factory credentials** (`admin` / `admin`, PIN `12345678`) only produce a
  warning; they do not block LAN start or physical control.
- The security and run-journal data are protected by file permissions only (no
  encryption at rest). Run evidence has no retention policy (development use).
- The release bundle is **unsigned** until the W02 key ceremony is done.
- On Windows, an existing credentials directory that a broad group can access is
  only warned about, never changed.

## 4. Author's self-review (2026-12-11; not independent)

| Check | Result |
| --- | --- |
| `ruff --select S` (bandit rules) over `chamber_web`: 36 hits | no `eval`/`exec`, `pickle`, `shell=True`, unsafe YAML, weak crypto or hard-coded password. 15 `S101` are type-narrowing/state asserts, never authorization decisions; nothing runs Python with `-O`. 7 `S110` are cleanup `try/except/pass`. 5 `S608` are false positives (the interpolated column lists are fixed constants; all values are bound). 2 `S310`: the update-index URL must start with `https://`. 7 `S603/S607`: fixed argument lists; the one that mattered (bare `icacls`/`whoami` on Windows) is fixed in PR #175 |
| `pip-audit` of the shipped runtime closure | no known vulnerabilities (CVE-2026-126360 fixed by upgrading to `opentelemetry-api` 1.45.2); the pinned Vötsch driver is not on PyPI and cannot be audited this way |
| Secret scan of tracked files (private keys, token formats, hard-coded credentials in application code) | no matches. `tests/fixtures/upgrade/` deliberately contains a throwaway key and test accounts (see its README) |
| Windows credentials directory | a directory the server creates is private; verified on Windows 11 (`windows_bundle_qa.ps1`) |
| Not examined | dependency licences and build provenance (separate W02 items); the chamber driver's own protocol code; anything on a real network |

## 5. Questions for the reviewer

1. Session handling: fixation and cookie rotation on login, expiry (idle 30 min /
   absolute 8 h in the General profile), revocation on logout, password change and
   role change, including already-open WebSocket connections.
2. Is every state-changing NiceGUI event guarded server-side with session + CSRF +
   permission? Is any handler reachable with only a stale page binding?
3. Host/Origin/CIDR middleware: bypass through proxies, `X-Forwarded-*`, IPv6,
   or WebSocket upgrade; behaviour when TLS is configured wrongly.
4. Brute-force controls: account lockout and client throttling, the shared KDF
   concurrency limit (login denial of service?), timing of unknown vs known users.
5. Audit chain: tamper evidence, truncation, key custody (`audit_hmac_key` next to
   the data it protects), and what a restore does to it.
6. Backup and restore: manifest signature, path handling, rollback of an older
   signed backup, secret exclusion.
7. Plugins: can an Operator or Viewer influence which adapter code is loaded or
   which URL is fetched? Trust placed in the allow-list environment variable.
8. Profile import (CSV/ZIP): size and zip-bomb limits, path traversal, parser
   robustness.
9. Lease and STOP logic: races between operator, profile runner and administrator
   takeover; can a lower role keep a chamber running or block STOP?
10. HIL PIN mechanism: state-file permissions, expiry, serialization of runs.
11. Defaults: is the accepted-risk set in section 3 acceptable for the intended
    network, and which of them should block a LAN deployment?

## 6. Expected result

A short report: scope reviewed, method, findings with severity and a
recommendation each, what was not reviewed, reviewer identity and date. The
release record (R01) cites that report; findings rated high or above are fixed
or explicitly accepted by the owner before the decision.

## 7. How to reproduce the evidence

```bash
git clone https://github.com/ami3go/VotschTechnik-climate-chamber-GUI && cd VotschTechnik-climate-chamber-GUI
git checkout v1.0.0rc1
python3 setup_environment.py --with-tests
.venv/bin/python -m pytest -q tests --ignore=tests/hardware --ignore=tests/test_h01_browser_e2e.py
.venv/bin/ruff check chamber_web --select S
python scripts/ci_local.py run --quick          # the CI jobs on your machine (Linux/macOS/WSL)
bash scripts/linux_install_qa.sh --ref v1.0.0rc1 --tests    # in a clean container, see CLEAN_MACHINE_QA.md
# Windows: scripts/windows_bundle_qa.ps1 on a clean machine, see WINDOWS_BUNDLE_QA.md
```

The release workflow publishes the unsigned bundle and its SHA-256 as the
`ClimateChamber-1.0.0rc1-preproduction-UNSIGNED` artifact of the tag's run.
