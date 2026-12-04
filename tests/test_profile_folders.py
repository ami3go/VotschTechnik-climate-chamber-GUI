"""Operator folders for the saved-profile library (organisation only)."""
from __future__ import annotations

import sqlite3

import pytest

from chamber_web.pages.profile_tree import (
    LIB_LABEL, folder_choices, index_nodes, library_nodes, node_path, profile_node_id,
    folder_node_id, automotive_nodes,
)
from chamber_web.persistence.profile_folders import (
    FolderNotFoundError, FolderSchemaError, MAX_FOLDER_DEPTH, ProfileFolderStore,
)
from chamber_web.persistence.profiles import ProfileStore
from chamber_web.services.profile_editor import ProfileEditorService


@pytest.fixture
def editor(tmp_path):
    return ProfileEditorService(ProfileStore(tmp_path / "profiles.sqlite3"), "chamber-A",
                                ProfileFolderStore(tmp_path / "profiles.folders.sqlite3"))


def _saved(editor, name, folder_id=None):
    draft = editor.set_metadata(editor.new_draft(), "name", name)
    return editor.save(draft, folder_id=folder_id)


def test_folders_nest_rename_move_and_only_empty_folders_delete(editor):
    oem = editor.create_folder("OEM A")
    project = editor.create_folder("Project X", oem.folder_id)
    assert project.parent_id == oem.folder_id
    with pytest.raises(ValueError, match="already exists"):
        editor.create_folder("oem a")  # case-insensitive per parent
    editor.create_folder("Project X")  # same name elsewhere is fine
    renamed = editor.rename_folder(project.folder_id, "Project Y")
    assert renamed.name == "Project Y"
    with pytest.raises(ValueError, match="into itself"):
        editor.move_folder(oem.folder_id, project.folder_id)
    saved = _saved(editor, "Cold soak", project.folder_id)
    assert editor.placements() == {saved.profile_id: project.folder_id}
    with pytest.raises(ValueError, match="Only empty folders"):
        editor.delete_folder(project.folder_id)
    editor.move_profile(saved.profile_id, None)
    assert editor.placements() == {}
    editor.delete_folder(project.folder_id)
    assert [f.name for f in editor.folders()] == ["OEM A", "Project X"]


def test_moving_a_profile_never_creates_a_revision(editor):
    folder = editor.create_folder("Campaign 1")
    saved = _saved(editor, "Heat")
    editor.move_profile(saved.profile_id, folder.folder_id)
    assert editor.open(saved.profile_id).expected_revision == 1
    duplicate = editor.duplicate(editor.open(saved.profile_id))
    assert editor.placements()[duplicate.profile_id] == folder.folder_id  # next to its source


def test_folders_and_placements_are_chamber_scoped(tmp_path):
    store = ProfileStore(tmp_path / "p.sqlite3")
    folders = ProfileFolderStore(tmp_path / "f.sqlite3")
    a = ProfileEditorService(store, "chamber-A", folders)
    b = ProfileEditorService(store, "chamber-B", folders)
    folder = a.create_folder("OEM A")
    assert b.folders() == ()
    other = _saved(b, "B profile")
    with pytest.raises(FolderNotFoundError):
        b.move_profile(other.profile_id, folder.folder_id)
    with pytest.raises(LookupError):  # a profile of another chamber cannot be filed
        a.move_profile(other.profile_id, folder.folder_id)


def test_folder_names_are_validated_and_depth_is_limited(editor):
    for bad in ("", "   ", "a/b", "a\\b", "x" * 81, "bell\x07", None):
        with pytest.raises(ValueError):
            editor.create_folder(bad)
    assert editor.create_folder("  spaced   name ").name == "spaced name"
    parent = None
    for level in range(MAX_FOLDER_DEPTH):
        parent = editor.create_folder(f"L{level}", parent).folder_id
    with pytest.raises(ValueError, match="nested"):
        editor.create_folder("too deep", parent)


def test_folder_database_is_separate_and_fails_closed_on_unknown_schema(tmp_path):
    path = tmp_path / "f.sqlite3"
    ProfileFolderStore(path)
    ProfileFolderStore(path)  # reopen recognised schema
    db = sqlite3.connect(path)
    db.execute("CREATE TABLE extra(x)")
    db.commit()
    db.close()
    with pytest.raises(FolderSchemaError):
        ProfileFolderStore(path)
    other = tmp_path / "other.sqlite3"
    db = sqlite3.connect(other)
    db.execute("CREATE TABLE something(x)")
    db.commit()
    db.close()
    with pytest.raises(FolderSchemaError):
        ProfileFolderStore(other)


def test_saving_into_a_missing_folder_is_refused_before_anything_is_created(editor):
    with pytest.raises(ValueError, match="Folder not found"):
        _saved(editor, "Nowhere", "00000000-0000-4000-8000-000000000000")
    assert editor.profiles() == ()


def test_service_without_folder_store_keeps_a_flat_library(tmp_path):
    flat = ProfileEditorService(ProfileStore(tmp_path / "p.sqlite3"), "chamber-A")
    assert flat.folders() == () and flat.placements() == {}
    with pytest.raises(ValueError, match="not available"):
        flat.create_folder("OEM")


def test_tree_nodes_paths_and_move_choices(editor):
    oem = editor.create_folder("OEM A")
    project = editor.create_folder("Project X", oem.folder_id)
    inside = _saved(editor, "Inside", project.folder_id)
    top = _saved(editor, "Top level")
    root = library_nodes(editor.folders(), editor.all_profiles(), editor.placements())
    assert [n["label"] for n in root["children"]] == ["OEM A", "Top level"]
    by_id, parent = index_nodes([root])
    assert node_path(profile_node_id(inside.profile_id), by_id, parent) == [
        LIB_LABEL, "OEM A", "Project X", "Inside"]
    assert parent[profile_node_id(top.profile_id)] == "lib"
    assert by_id[folder_node_id(oem.folder_id)]["badge"] == "1"
    choices = folder_choices(editor.folders(), exclude_subtree_of=oem.folder_id)
    assert list(choices) == [""]  # a folder cannot move into itself or below
    assert folder_choices(editor.folders())[project.folder_id] == \
        f"{LIB_LABEL} › OEM A › Project X"


def test_automotive_tree_groups_methods_by_category_and_standard():
    from chamber_web.services.automotive_profile_templates import (
        method_templates, standard_templates)
    from chamber_web.services.automotive_partial_profiles import PARTIAL_METHOD_IDS
    methods = {m.id: m for m in method_templates()}
    root = automotive_nodes(standard_templates(), methods, PARTIAL_METHOD_IDS)
    by_id, _ = index_nodes([root])
    assert by_id["method:S001:ISO-COLD-OP"]["badge"] == "ready"
    assert by_id["method:S001:ISO-STEP"]["badge"] == "partial"
    assert by_id["method:S001:ISO-CYCLE-SMALL"]["badge"] == "parameters"
    assert sum(1 for key in by_id if key.startswith("std:")) == len(standard_templates())
