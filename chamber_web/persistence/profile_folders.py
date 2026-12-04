"""Operator folders for the saved-profile library (per stable chamber_id).

Folders are pure organisation: they never change a profile's content or its
immutable revisions, and moving a profile does not create a revision. They
live in their OWN SQLite file so the version-1 profile/revision schema (which
fails closed on any schema difference) stays untouched; an older application
simply ignores this file and shows every profile at the top level.
"""
from __future__ import annotations

import sqlite3
import unicodedata
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterator
from uuid import UUID, uuid4

from chamber_web.domain.chamber import validate_chamber_id

_SCHEMA_VERSION = 1
_APP_ID = 0x43484644  # CHFD
MAX_FOLDER_NAME = 80
MAX_FOLDER_DEPTH = 8
MAX_FOLDERS_PER_CHAMBER = 1000


class FolderSchemaError(RuntimeError):
    """Unknown or inconsistent folder database: never migrate implicitly."""


class FolderNotFoundError(LookupError):
    """Missing folder or one belonging to a different chamber."""


@dataclass(frozen=True)
class ProfileFolder:
    chamber_id: str
    folder_id: str
    parent_id: str | None
    name: str
    created_at_utc: str


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="microseconds")


def _uuid(value: object, what: str) -> str:
    if not isinstance(value, str):
        raise ValueError("Invalid " + what)
    try:
        parsed = UUID(value)
    except (ValueError, AttributeError) as exc:
        raise ValueError("Invalid " + what) from exc
    if str(parsed) != value:
        raise ValueError("Invalid " + what)
    return value


def folder_name(value: object) -> str:
    """Validated display name: 1..80 printable characters, no path separators."""
    if not isinstance(value, str):
        raise ValueError("Folder name must be text")
    name = " ".join(value.split())
    if not 1 <= len(name) <= MAX_FOLDER_NAME:
        raise ValueError(f"Folder name must contain 1..{MAX_FOLDER_NAME} characters")
    if any(ch in "/\\" or unicodedata.category(ch).startswith("C") for ch in name):
        raise ValueError("Folder name cannot contain / \\ or control characters")
    return name


class ProfileFolderStore:
    """One SQLite file; each call opens its own connection, writes use BEGIN IMMEDIATE."""

    def __init__(self, database_path: str | Path):
        self.path = Path(database_path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self._transaction() as db:
            version = db.execute("PRAGMA user_version").fetchone()[0]
            app_id = db.execute("PRAGMA application_id").fetchone()[0]
            if version == 0 and app_id == 0:
                existing = db.execute(
                    "SELECT name FROM sqlite_master WHERE name NOT LIKE 'sqlite_%'"
                ).fetchone()
                if existing:
                    raise FolderSchemaError("Unversioned nonempty database: refusing overwrite")
                self._create_schema(db)
            elif version != _SCHEMA_VERSION or app_id != _APP_ID:
                raise FolderSchemaError("Unsupported folder database version or application ID")
            self._verify_schema(db)

    def _connect(self) -> sqlite3.Connection:
        connection = sqlite3.connect(str(self.path), timeout=5, isolation_level=None)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys=ON")
        connection.execute("PRAGMA busy_timeout=5000")
        connection.execute("PRAGMA synchronous=FULL")
        return connection

    @contextmanager
    def _transaction(self) -> Iterator[sqlite3.Connection]:
        connection = self._connect()
        try:
            connection.execute("BEGIN IMMEDIATE")
            yield connection
            connection.commit()
        except BaseException:
            connection.rollback()
            raise
        finally:
            connection.close()

    @contextmanager
    def _read(self) -> Iterator[sqlite3.Connection]:
        connection = self._connect()
        try:
            yield connection
        finally:
            connection.close()

    @staticmethod
    def _create_schema(db: sqlite3.Connection) -> None:
        statements = (
            "CREATE TABLE folders ("
            "folder_id TEXT PRIMARY KEY, chamber_id TEXT NOT NULL, "
            "parent_id TEXT REFERENCES folders(folder_id), "
            "name TEXT NOT NULL, name_key TEXT NOT NULL, created_at_utc TEXT NOT NULL)",
            "CREATE UNIQUE INDEX folders_unique_name ON folders("
            "chamber_id, ifnull(parent_id, ''), name_key)",
            "CREATE TABLE placements ("
            "chamber_id TEXT NOT NULL, profile_id TEXT NOT NULL, "
            "folder_id TEXT NOT NULL REFERENCES folders(folder_id), "
            "PRIMARY KEY (chamber_id, profile_id))",
            "CREATE INDEX placements_by_folder ON placements(folder_id)",
        )
        for statement in statements:
            db.execute(statement)
        db.execute(f"PRAGMA application_id={_APP_ID}")
        db.execute(f"PRAGMA user_version={_SCHEMA_VERSION}")

    @staticmethod
    def _verify_schema(db: sqlite3.Connection) -> None:
        def schema(connection: sqlite3.Connection) -> dict:
            return {row[0]: (row[1], row[2], row[3]) for row in connection.execute(
                "SELECT name, type, tbl_name, sql FROM sqlite_master "
                "WHERE name NOT LIKE 'sqlite_%'")}

        expected_db = sqlite3.connect(":memory:")
        try:
            ProfileFolderStore._create_schema(expected_db)
            expected = schema(expected_db)
        finally:
            expected_db.close()
        if schema(db) != expected:
            raise FolderSchemaError("Folder database schema differs from recognized version 1")

    @staticmethod
    def _folder(row: sqlite3.Row) -> ProfileFolder:
        return ProfileFolder(row["chamber_id"], row["folder_id"], row["parent_id"],
                             row["name"], row["created_at_utc"])

    @staticmethod
    def _find(db: sqlite3.Connection, chamber_id: str, folder_id: str) -> sqlite3.Row:
        row = db.execute("SELECT * FROM folders WHERE chamber_id=? AND folder_id=?",
                         (chamber_id, _uuid(folder_id, "folder ID"))).fetchone()
        if row is None:
            raise FolderNotFoundError("Folder not found")
        return row

    @staticmethod
    def _depth(db: sqlite3.Connection, chamber_id: str, folder_id: str | None) -> int:
        depth = 0
        while folder_id is not None:
            depth += 1
            if depth > MAX_FOLDER_DEPTH + 1:
                raise FolderSchemaError("Folder hierarchy is inconsistent")
            folder_id = ProfileFolderStore._find(db, chamber_id, folder_id)["parent_id"]
        return depth

    @staticmethod
    def _unique(db: sqlite3.Connection, chamber_id: str, parent_id: str | None,
                name: str, *, exclude: str | None = None) -> None:
        row = db.execute(
            "SELECT folder_id FROM folders WHERE chamber_id=? AND ifnull(parent_id,'')=? "
            "AND name_key=?", (chamber_id, parent_id or "", name.casefold())).fetchone()
        if row is not None and row["folder_id"] != exclude:
            raise ValueError(f"A folder named “{name}” already exists here")

    def folders(self, chamber_id: str) -> tuple[ProfileFolder, ...]:
        validate_chamber_id(chamber_id)
        with self._read() as db:
            return tuple(self._folder(row) for row in db.execute(
                "SELECT * FROM folders WHERE chamber_id=? ORDER BY name_key, folder_id",
                (chamber_id,)))

    def placements(self, chamber_id: str) -> dict[str, str]:
        """profile_id -> folder_id; profiles without an entry sit at the top level."""
        validate_chamber_id(chamber_id)
        with self._read() as db:
            return {row["profile_id"]: row["folder_id"] for row in db.execute(
                "SELECT profile_id, folder_id FROM placements WHERE chamber_id=?",
                (chamber_id,))}

    def create_folder(self, chamber_id: str, name: object,
                      parent_id: str | None = None) -> ProfileFolder:
        validate_chamber_id(chamber_id)
        name = folder_name(name)
        folder_id, now = str(uuid4()), _utc_now()
        with self._transaction() as db:
            if parent_id is not None:
                self._find(db, chamber_id, parent_id)
            if self._depth(db, chamber_id, parent_id) >= MAX_FOLDER_DEPTH:
                raise ValueError(f"Folders can be nested at most {MAX_FOLDER_DEPTH} levels deep")
            count = db.execute("SELECT count(*) FROM folders WHERE chamber_id=?",
                               (chamber_id,)).fetchone()[0]
            if count >= MAX_FOLDERS_PER_CHAMBER:
                raise ValueError(f"At most {MAX_FOLDERS_PER_CHAMBER} folders per chamber")
            self._unique(db, chamber_id, parent_id, name)
            db.execute("INSERT INTO folders VALUES (?,?,?,?,?,?)",
                       (folder_id, chamber_id, parent_id, name, name.casefold(), now))
            return self._folder(self._find(db, chamber_id, folder_id))

    def rename_folder(self, chamber_id: str, folder_id: str, name: object) -> ProfileFolder:
        validate_chamber_id(chamber_id)
        name = folder_name(name)
        with self._transaction() as db:
            row = self._find(db, chamber_id, folder_id)
            self._unique(db, chamber_id, row["parent_id"], name, exclude=folder_id)
            db.execute("UPDATE folders SET name=?, name_key=? WHERE folder_id=?",
                       (name, name.casefold(), folder_id))
            return self._folder(self._find(db, chamber_id, folder_id))

    def move_folder(self, chamber_id: str, folder_id: str,
                    parent_id: str | None) -> ProfileFolder:
        validate_chamber_id(chamber_id)
        with self._transaction() as db:
            row = self._find(db, chamber_id, folder_id)
            cursor = parent_id
            while cursor is not None:  # refuse moving a folder into itself / below itself
                if cursor == folder_id:
                    raise ValueError("A folder cannot be moved into itself")
                cursor = self._find(db, chamber_id, cursor)["parent_id"]

            def height(fid: str) -> int:
                children = [r["folder_id"] for r in db.execute(
                    "SELECT folder_id FROM folders WHERE parent_id=?", (fid,))]
                return 1 + max((height(c) for c in children), default=0)

            if self._depth(db, chamber_id, parent_id) + height(folder_id) > MAX_FOLDER_DEPTH:
                raise ValueError(f"Folders can be nested at most {MAX_FOLDER_DEPTH} levels deep")
            self._unique(db, chamber_id, parent_id, row["name"], exclude=folder_id)
            db.execute("UPDATE folders SET parent_id=? WHERE folder_id=?",
                       (parent_id, folder_id))
            return self._folder(self._find(db, chamber_id, folder_id))

    def delete_folder(self, chamber_id: str, folder_id: str) -> None:
        """Only empty folders: profiles are never deleted or orphaned by this."""
        validate_chamber_id(chamber_id)
        with self._transaction() as db:
            self._find(db, chamber_id, folder_id)
            if db.execute("SELECT 1 FROM folders WHERE parent_id=?", (folder_id,)).fetchone() \
                    or db.execute("SELECT 1 FROM placements WHERE folder_id=?",
                                  (folder_id,)).fetchone():
                raise ValueError("Only empty folders can be deleted: move its profiles "
                                 "and subfolders out first")
            db.execute("DELETE FROM folders WHERE folder_id=?", (folder_id,))

    def place_profile(self, chamber_id: str, profile_id: str,
                      folder_id: str | None) -> None:
        """Put a profile in a folder (None = top level). Existence of the profile
        itself is checked by the caller against the authoritative ProfileStore."""
        validate_chamber_id(chamber_id)
        _uuid(profile_id, "profile ID")
        with self._transaction() as db:
            if folder_id is None:
                db.execute("DELETE FROM placements WHERE chamber_id=? AND profile_id=?",
                           (chamber_id, profile_id))
                return
            self._find(db, chamber_id, folder_id)
            db.execute("INSERT INTO placements VALUES (?,?,?) ON CONFLICT(chamber_id, "
                       "profile_id) DO UPDATE SET folder_id=excluded.folder_id",
                       (chamber_id, profile_id, folder_id))
