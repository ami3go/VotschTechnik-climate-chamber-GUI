# Windows bundle QA script

`scripts/windows_bundle_qa.ps1` is a repeatable functional check of an offline
Windows bundle (`ClimateChamber-Web-Windows-x64-<version>-preproduction-offline.zip`)
on the machine it runs on. Use it on a clean Windows 10 or 11 machine and keep
the result folder as evidence for the clean-machine QA gate (Stage 2 S2-04).

```powershell
powershell -ExecutionPolicy Bypass -File windows_bundle_qa.ps1 `
    -BundleZip C:\drop\ClimateChamber-Web-Windows-x64-1.0.0rc1-preproduction-offline.zip
```

`-Sha256File` defaults to `<zip>.sha256` (published next to the zip by the
release workflow), `-OutDir` to a `qa-results` folder beside the script and
`-WorkDir` to `C:\qa`. Results go to `<OutDir>\<timestamp>\`: `log.txt`,
`results.json`, `DONE.txt` and the server logs. A non-zero failed count in
`DONE.txt` means the bundle did not pass.

## What it checks (32 checks)

| Area | Check |
| --- | --- |
| Machine | no Python on `PATH` (the bundle must be self-contained) |
| Integrity | ZIP SHA-256 equals the published checksum; every file equals `SHA256SUMS.txt`; the icon sprite is in the bundle |
| Executables | `--version`; frozen `--self-test` (no physical device opened) |
| Server | serves `/login` on loopback only; names the application; serves the icon sprite as `image/svg+xml`; refuses path traversal under `/_lucide`; an unauthenticated `/` carries no dashboard content; data is created in the configured directories |
| Data safety | `--backup-data` and `--verify-data` from the frozen server; the backup holds no secret key files |
| Recovery | the server restarts after being killed hard (no stale lock or port) |
| Launcher | `--no-browser` starts the server and proves its identity; `--check-only` recognises the same server |
| Credentials directory ACLs | the default security directory (`%USERPROFILE%\.chamber_web\security`) is accessible only to the user, SYSTEM and Administrators; a **custom** `CHAMBER_SECURITY_DIR` the server creates (under a folder that grants Authenticated Users/Users) is made private, its files inherit that, the parent is untouched and the same user can restart on it; an **existing** open directory is left unchanged and the server logs a warning naming the broad groups |

It also **records, without judging**: OS build, free disk space, the ACL of the
default security directory, application log files, the Authenticode status of the
server (unsigned is expected until the W02 key ceremony) and Defender status.

## Limits

- It runs the bundle's **simulator**. No chamber, network device or credential
  is used, and it is not HIL.
- It is **not** the disconnected acceptance: run it on a machine without
  network access for that, and attach the result.
- It does not check the publisher signature (`scripts/w02_release`), SmartScreen
  or Mark-of-the-Web behaviour (files extracted from a downloaded ZIP), a
  service/logoff/reboot lifecycle, or power loss during a run.
- It starts servers on ports 18791-18795 (the launcher's on 18792); stop other
  software using them first.
- It cannot test a UAC-filtered, non-elevated token (the VM user is an
  administrator and runs elevated). The ACL code grants the user's own SID, which
  both the elevated and the filtered token carry, to avoid a lock-out.
- Side effects: `C:\qa` is replaced on every run (it holds the extracted bundle
  and test data). `%USERPROFILE%\.chamber_web` is created for the default-location
  check and removed again only if it did not exist before.

## Recorded runs

2026-12-05/06, Windows 11 Enterprise LTSC Evaluation build 26100 (Docker/WinBoat
virtual machine, PowerShell 5.1, administrator, network reachable):

| Bundle built from | Result |
| --- | --- |
| `9f7a680` (`1.0.0rc1`, unsigned) | 23 checks, 0 failed |
| `18af0e6` (private credentials directories, PR #166) | **32 checks, 0 failed** |

These are engineering evidence from a virtual machine, not the signed-off
clean-machine acceptance.
