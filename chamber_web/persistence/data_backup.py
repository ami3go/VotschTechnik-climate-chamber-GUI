"""Offline signed backup of ALL persistent application data.

Covers what the security-only backup (``chamber_web.security.backup``) does
not: profiles and folders, the G07 run journal with its evidence files, and
the chamber catalogue / server settings. Same trust model:

- SQLite files are copied with the online backup API (consistent while the
  server runs); every file is listed with its SHA-256 in a manifest that is
  HMAC-signed with the escrowed ``backup_signing_key`` of the security
  directory. The key itself is never written into a backup.
- Security-directory secrets (signing, audit, cookie keys) are never copied:
  only the allow-listed files below are.
- A restore is staged into a NEW empty directory, never over live data. All
  sessions in the restored security database are revoked and recovery tokens
  deleted; the operator stops the server and points it at the staged tree.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import os
import secrets
import shutil
import sqlite3
import time
from contextlib import closing
from pathlib import Path, PurePosixPath

from chamber_web.security.backup import BackupError, _key, _signed_manifest
from chamber_web.security.private_dir import ensure_private_directory, restrict_to_current_user

FORMAT = "chamber-data-backup-v1"
MAX_TOTAL_BYTES = 8 * 1024 * 1024 * 1024
SECURITY_FILES = ("security.sqlite3", "chambers.json", "server_settings.json",
                  "chamber_settings.json")
_SQLITE_SIDECARS = ("-journal", "-wal", "-shm")


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for piece in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(piece)
    return digest.hexdigest()


def _is_sqlite(path: Path) -> bool:
    try:
        with path.open("rb") as stream:
            return stream.read(16) == b"SQLite format 3\x00"
    except OSError:
        return False


def _copy_sqlite(source: Path, destination: Path) -> None:
    destination.parent.mkdir(parents=True, exist_ok=True)
    uri = f"file:{source.resolve().as_posix()}?mode=ro"
    with closing(sqlite3.connect(uri, uri=True, timeout=10)) as src, closing(
            sqlite3.connect(destination)) as dest:
        # One step (pages=-1): a single read transaction, so the copy is one
        # consistent snapshot and is guaranteed to terminate. A stepped backup
        # restarts if another connection commits between steps (possible on a
        # large journal during a profile run). Writers wait at most for the
        # copy, well inside their 10 s busy timeout for realistic sizes.
        src.backup(dest, pages=-1)
    with closing(sqlite3.connect(f"file:{destination.as_posix()}?mode=ro",
                                 uri=True)) as check:
        if check.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
            raise BackupError(f"SQLite integrity check failed: {source.name}")


def _copy_file(source: Path, destination: Path) -> None:
    destination.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(source, destination)


def _sources(security_dir: Path, profile_db: Path, run_root: Path):
    """(archive-relative POSIX path, source path) for every file to back up."""
    for name in SECURITY_FILES:
        path = security_dir / name
        if path.is_file() and not path.is_symlink():
            yield f"security/{name}", path
    for path in (profile_db, profile_db.with_name(profile_db.stem + ".folders.sqlite3")):
        if path.is_file() and not path.is_symlink():
            yield f"profiles/{path.name}", path
    if run_root.is_dir():
        for path in sorted(run_root.rglob("*")):
            if path.is_symlink():
                raise BackupError(f"Symlink in run journal refused: {path}")
            if not path.is_file() or path.name.endswith(_SQLITE_SIDECARS):
                continue  # sidecars are folded in by the SQLite backup API
            yield "runs/" + path.relative_to(run_root).as_posix(), path


def backup_application_data(security_dir: Path, profile_db: Path, run_root: Path,
                            destination: Path) -> Path:
    """Write a signed backup directory; the destination must not exist."""
    destination = Path(destination)
    if destination.exists() or destination.is_symlink():
        raise BackupError("Backup destination already exists")
    key = _key(Path(security_dir), create=True)
    scratch = destination.with_name(destination.name + "." + secrets.token_hex(8) + ".tmp")
    files: dict[str, dict] = {}
    total = 0
    try:
        scratch.mkdir(parents=True)
        restrict_to_current_user(scratch)  # Windows: the backup holds the credential database
        for relative, source in _sources(Path(security_dir), Path(profile_db),
                                         Path(run_root)):
            target = scratch / relative
            if _is_sqlite(source):
                _copy_sqlite(source, target)
            else:
                _copy_file(source, target)
            size = target.stat().st_size
            total += size
            if total > MAX_TOTAL_BYTES:
                raise BackupError("Application backup exceeds size limit")
            files[relative] = {"size": size, "sha256": _sha256(target),
                               "sqlite": _is_sqlite(target)}
        if "security/security.sqlite3" not in files:
            raise BackupError("Security database missing; nothing consistent to back up")
        payload = {"format": FORMAT, "created_utc": int(time.time()),
                   "files": files}
        (scratch / "manifest.json").write_text(
            json.dumps(_signed_manifest(payload, key), sort_keys=True, indent=1) + "\n",
            encoding="utf-8")
        os.replace(scratch, destination)
        return destination
    finally:
        if scratch.exists():
            shutil.rmtree(scratch, ignore_errors=True)


def _safe_relative(name: str) -> PurePosixPath:
    relative = PurePosixPath(name)
    if (relative.is_absolute() or ".." in relative.parts or not relative.parts
            or relative.parts[0] not in ("security", "profiles", "runs")
            or "\\" in name or ":" in name):
        raise BackupError(f"Unsafe path in backup manifest: {name!r}")
    return relative


def verify_application_backup(security_dir: Path, backup: Path) -> dict:
    """Check the signature, every hash and size, and that no file was added."""
    backup = Path(backup)
    manifest = backup / "manifest.json"
    if backup.is_symlink() or not backup.is_dir() or not manifest.is_file():
        raise BackupError("Missing or unsafe application backup")
    try:
        signed = json.loads(manifest.read_text(encoding="utf-8"))
        payload, supplied = signed["payload"], signed["mac_sha256"]
        expected = _signed_manifest(payload, _key(Path(security_dir), create=False))
        if not isinstance(supplied, str) or not hmac.compare_digest(
                supplied, expected["mac_sha256"]):
            raise BackupError("Backup manifest signature mismatch")
        if payload["format"] != FORMAT:
            raise BackupError("Unknown application backup format")
        listed = set()
        for name, meta in payload["files"].items():
            path = backup / _safe_relative(name)
            listed.add(path.resolve())
            if (path.is_symlink() or not path.is_file()
                    or path.stat().st_size != meta["size"]
                    or _sha256(path) != meta["sha256"]):
                raise BackupError(f"Backup content mismatch: {name}")
        present = {p.resolve() for p in backup.rglob("*")
                   if p.is_file() and p.name != "manifest.json"}
        if present - listed:
            raise BackupError("Backup contains files not in the signed manifest")
    except (KeyError, ValueError, TypeError, OSError) as exc:
        raise BackupError("Invalid application backup manifest") from exc
    return payload


def stage_application_restore(security_dir: Path, backup: Path, target: Path) -> dict:
    """Stage a verified backup into a NEW empty directory; returns the env to use."""
    payload = verify_application_backup(security_dir, backup)
    target = Path(target)
    if target.is_symlink() or (target.exists() and any(target.iterdir())):
        raise BackupError("Restore requires a new empty directory")
    ensure_private_directory(target)
    if os.name != "nt":
        target.chmod(0o700)
    for name in payload["files"]:
        relative = _safe_relative(name)
        _copy_file(Path(backup) / relative, target / relative)
    security = target / "security"
    with closing(sqlite3.connect(security / "security.sqlite3")) as db:
        # Sessions from a backup are never resurrected as authenticated.
        db.execute("UPDATE sessions SET revoked=1")
        tables = {r[0] for r in db.execute(
            "SELECT name FROM sqlite_master WHERE type='table'")}
        if "recovery_tokens" in tables:
            db.execute("DELETE FROM recovery_tokens")
        db.commit()
    # The audit verification key is escrowed separately (never in a backup);
    # the restored audit chain stays verifiable only with the original key.
    source_key = Path(security_dir) / "audit_hmac_key"
    if source_key.is_file() and not source_key.is_symlink():
        fd = os.open(security / "audit_hmac_key", os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        with os.fdopen(fd, "wb") as output:
            output.write(source_key.read_bytes())
    if os.name != "nt":
        for path in security.iterdir():
            path.chmod(0o600)
        security.chmod(0o700)
    environment = {"CHAMBER_SECURITY_DIR": str(security.resolve())}
    profile_files = [n for n in payload["files"] if n.startswith("profiles/")
                     and not n.endswith(".folders.sqlite3")]
    if profile_files:
        environment["CHAMBER_PROFILE_DB"] = str((target / profile_files[0]).resolve())
    if any(n.startswith("runs/") for n in payload["files"]):
        environment["CHAMBER_RUN_JOURNAL_DIR"] = str((target / "runs").resolve())
    return environment
