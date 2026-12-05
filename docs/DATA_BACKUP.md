# Application data backup and restore

`--backup-data` backs up **all** persistent data of one server installation.
The older `--backup-security` covers only the security database.

| Included | Source |
| --- | --- |
| Accounts, sessions, audit chain | `security.sqlite3` in `CHAMBER_SECURITY_DIR` |
| Chamber catalogue and server settings | `chambers.json`, `server_settings.json`, `chamber_settings.json` |
| Profiles and folders | `CHAMBER_PROFILE_DB` and its `.folders.sqlite3` |
| Run journal and run evidence | everything under `CHAMBER_RUN_JOURNAL_DIR` |

**Never included:** `backup_signing_key`, `audit_hmac_key`, the NiceGUI cookie
secret, or any other file in the security directory. Escrow those separately.
The backup manifest is HMAC-signed with `backup_signing_key`, so a backup can
only be verified or restored with that key.

SQLite files are copied with the online backup API, so a backup is consistent
while the server is running.

## Commands

Run these as the **same OS account** and with the **same `CHAMBER_*`
environment** as the server. On Windows, use the bundle's
`server\ClimateChamberServer.exe`; from a checkout, use
`python -m chamber_web.desktop_runtime`.

```text
ClimateChamberServer.exe --backup-data D:\Backups\chamber-2026-12-05
ClimateChamberServer.exe --verify-data D:\Backups\chamber-2026-12-05
ClimateChamberServer.exe --stage-restore-data D:\Backups\chamber-2026-12-05 --restore-directory D:\ChamberRestore
```

- Backup and verify need a local terminal, or
  `CHAMBER_UNATTENDED_MAINTENANCE=1` for a scheduled task.
- The backup destination must not exist yet.
- Verification fails on any changed, missing or added file and on a modified
  manifest.

## Restore

1. Stage the backup with `--stage-restore-data`. It verifies the backup first,
   then writes it into the **new, empty** `--restore-directory`. Live data is
   never overwritten.
2. In the staged copy, all sessions are revoked and recovery tokens are
   deleted. Accounts, the chamber catalogue, profiles and runs are kept. The
   audit verification key is copied from the current installation.
3. Stop the server, then start it with the three `CHAMBER_*` paths the command
   prints (`CHAMBER_SECURITY_DIR`, `CHAMBER_PROFILE_DB`,
   `CHAMBER_RUN_JOURNAL_DIR`). For example, put them in `chamber.env`.
4. Sign in again and check the chambers. Every chamber reconnects with a fresh
   verified STOPPED readback, as on any start.

This is a software procedure. A site restore drill on the target Windows
machine is still a separate acceptance item (W02-C).
