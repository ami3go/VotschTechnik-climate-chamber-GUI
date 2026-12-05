# Long-soak rehearsal against the wire-level emulator — 2026-11-28

**EMULATOR REHEARSAL EVIDENCE ONLY. NOT physical chamber HIL evidence, not a
site/R01 acceptance.** Purpose: make `scripts/hil_soak.py` ready for a long
real-chamber soak by exercising it end-to-end (PIN gate → watchdog → G04/G05
service stack → pinned driver → TCP) against a device that speaks S!MPAC.

## Setup

| Item | Value |
|---|---|
| Emulator host | Milk-V DuoS (SG2000, riscv64), Fedora RISC-V, Python 3.13, Ethernet `192.168.31.170` |
| Emulator | `hardware-simulator/raspberry_pi/votsch_simulator.py` from `feat/wire-level-chamber-simulator` (`emulator-deploy/SOURCE_SHA`), systemd unit in `emulator-deploy/` |
| Identity | `VT 4011`, serial **`99990000000001`** (deliberately not the real chamber's serial) |
| HIL config | `CHAMBER_HIL_CHAMBER_ID=milkv-emulator`, envelope 20–30 °C |
| Driver | `VotschTechnikClimateChamber` 0.3.0 @ `d22dc05687cac4c5cdef440fb52b05965ed3d146` |
| Admission | operator-issued 24 h PIN via `scripts/hil_pin.sh run` (bench lock) |
| Watchdog | `scripts/h02_watchdog_command.py --timeout-s deadline+300 --idle-timeout-s 120 --cleanup-s 180` (60 s for runs before `e6ff56f`) |

Each run directory has `run-meta.txt` (exact commit, `dirty=0` for every run below), `soak/` (timeline, samples, summary) and `watchdog/` (process evidence). Fault runs have `fault-injection.log` (control port 2048).

## Final results (each at its own clean commit)

| Run | Commit | Verdict | Duration | Samples / non-GOOD | Latency mean/max ms | Final state |
|---|---|---|---|---|---|---|
| smoke-02 | `cb3a8d6` | PASSED | 339 s | 48 / 0 | 12 / 18 | STOP verified, setpoint restored |
| nominal-2h (25 °C 40 min, 27 °C 35 min, 24 °C 20 min, STOP, restart 24 °C 10 min) | `916f1ec` | **PASSED** | 6545 s | 1282 / 0 | 11 / 31 | 11/11 commands CONFIRMED, STOP verified |
| fault-silence (`SILENCE 25`) | `e6ff56f` | ABORTED (expected) | 118 s | 17 / 4 | 129 / 2015 | direct STOP verified on retry 2 |
| fault-drop (`DROP`) | `e6ff56f` | ABORTED (expected) | 135 s | 17 / 4 | 11 / 12 | direct STOP verified |
| fault-garbage (`GARBAGE 3`) | `e6ff56f` | ABORTED (expected) | 145 s | 17 / 4 | 11 / 13 | direct STOP verified on retry 3 |
| fault-offline (`OFFLINE`, `ONLINE` after 30 s) | `e6ff56f` | ABORTED (expected) | 153 s | 17 / 4 | 11 / 22 | direct STOP verified on retry 5 |
| fault-serial (`SET serial …0002`) | `7db30e7` | ABORTED (expected) | 219 s | 16 / 4 | 11 / 15 | postcheck sent **no command** to the mismatched device (24 checks); verdict requires manual STOP. Device was STOPPED by the GUI controller's STOP (see finding G-2) |

## Defects found and fixed (PR #124)

| # | Found by | Defect | Fix |
|---|---|---|---|
| 1 | code review, then nominal-2h run 1 | Sessions idle-expire after 30 min: sampling uses `view()` (`touch=False`), so neither soak session was refreshed. Run 1 at `a4c4d76` aborted at **1815 s** (`superseded` evidence: `nominal-2h-run1-a4c4d76-ABORTED-1815s`) | `a4c4d76` + `916f1ec`: keep both sessions alive each sample; renew logins every 6 h |
| 2 | smoke-01 | Unconditional admin `reconcile` after a verified operator STOP is refused since WP-03 ("No STOP/UNKNOWN latch") → every soak with a restart phase aborted | `cb3a8d6`: reconcile only when `stop_latched` |
| 3 | code review | `postcheck` exception → no `summary.json` | `a4c4d76`: verdict always written, never PASSED if final state unverified |
| 4 | fault-silence at `916f1ec` (`superseded-916f1ec/fault-silence`) | Single final STOP attempt fell inside a 25 s silence; soak exited leaving the device **RUNNING** | `e6ff56f`: bounded retry (`--stop-retry-s`, default 120 s) until fresh STOPPED readback; fail if still RUNNING after `stop()` |
| 5 | fault-drop at `916f1ec` | precheck refusal → traceback, no summary | `e6ff56f`: `REFUSED` summary, no chamber command |
| 6 | fault-serial at `e6ff56f` (`superseded-916f1ec/fault-serial-e6ff56f`) | postcheck wrote the setpoint to a device whose serial had changed | `7db30e7`: postcheck verifies serial first; never commands a mismatched device |

## Open findings for decision (not changed)

- **G-1 No reconnect after transport loss.** After one TCP drop/garbled frame/outage the GUI controller never reconnects (`chamber_controller.py`: "Controller cannot reconnect after failed/closed startup"); every poll is `UNKNOWN ERROR` and **GUI STOP fails** while the device is reachable. The soak is safe (direct STOP), but in interactive use the operator must STOP at the chamber panel/E-stop until the server is restarted. A bounded, identity-re-verifying reconnect is a G04 design decision.
- **G-2 GUI STOP reaches a serial-mismatched device.** `VotschBackend.stop()` sends STOP before identity is re-verified; the readback then raises `ChamberIdentityMismatch`. STOP is the safe command, but this contradicts "never control a mismatched endpoint". Decide explicitly.
- **G-3 Identity change detected only via the 15 s non-GOOD limit**, not as an immediate "serial changed" abort (dashboard identity is not populated on ERROR samples).
- **G-4 Simulator default serial equals the real chamber serial `58566207770010`.** Always override `--serial` on any emulator.
- **G-5** The main checkout's `.venv` had driver 0.2.0; use a venv built from `requirements-hardware.txt` (0.3.0 @ `d22dc05`) for the real run.

## Not covered

Session renewal at 6 h was verified only by fake-clock unit tests (no >6 h run). Real thermal behaviour, chamber STOP physics, real network equipment and site acceptance are outside an emulator rehearsal.
