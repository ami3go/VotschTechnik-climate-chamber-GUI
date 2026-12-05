"""Explorer tree for the Profiles page (pure data; no NiceGUI, no I/O).

Two top-level folders: the operator's saved Profile Library (with their own
folders) and the read-only Automotive Temperature Standards Library
(category > standard > method).
"""
from __future__ import annotations

from typing import Iterable

from chamber_web.icons import lucide_icon

LIB_ROOT = "lib"
AUTO_ROOT = "auto"
LIB_LABEL = "Profile Library"
AUTO_LABEL = "Automotive Temperature Standards Library"
FOLDER_KINDS = frozenset({"lib-root", "folder", "auto-root", "category", "standard"})


def folder_node_id(folder_id: str) -> str:
    return "folder:" + folder_id


def profile_node_id(profile_id: str) -> str:
    return "profile:" + profile_id


def method_node_id(standard_id: str, method_id: str) -> str:
    return f"method:{standard_id}:{method_id}"


def library_nodes(folders, profiles, placements: dict[str, str]) -> dict:
    """Profile Library root: folders first (by name), then profiles (by name)."""
    known = {f.folder_id for f in folders}
    children: dict[str | None, list] = {}
    for folder in folders:
        parent = folder.parent_id if folder.parent_id in known else None
        children.setdefault(parent, []).append(folder)
    placed: dict[str | None, list] = {}
    for header in profiles:
        folder = placements.get(header.profile_id)
        placed.setdefault(folder if folder in known else None, []).append(header)

    def build(parent: str | None, seen: frozenset) -> list[dict]:
        nodes = []
        for folder in sorted(children.get(parent, ()), key=lambda f: f.name.casefold()):
            if folder.folder_id in seen:  # defensive: never loop on a corrupt hierarchy
                continue
            sub = build(folder.folder_id, seen | {folder.folder_id})
            nodes.append({"id": folder_node_id(folder.folder_id), "label": folder.name,
                          "kind": "folder", "icon": lucide_icon("folder"), "tone": "folder",
                          "badge": str(_count_profiles(sub)) if sub else "",
                          "children": sub})
        for header in sorted(placed.get(parent, ()), key=lambda h: h.name.casefold()):
            nodes.append({"id": profile_node_id(header.profile_id), "label": header.name,
                          "kind": "profile", "icon": lucide_icon("description"), "tone": "profile",
                          "badge": f"rev {header.current_revision}"})
        return nodes

    tree = build(None, frozenset())
    return {"id": LIB_ROOT, "label": LIB_LABEL, "kind": "lib-root",
            "icon": lucide_icon("folder_special"), "tone": "root",
            "badge": str(len(profiles)), "children": tree}


def _count_profiles(nodes: Iterable[dict]) -> int:
    return sum(1 if n["kind"] == "profile" else _count_profiles(n.get("children", ()))
               for n in nodes)


def method_status(method, partial_ids, generic_ids=frozenset()) -> tuple[str, str]:
    """(badge, tone) for an automotive method leaf."""
    if method.id in generic_ids:
        return "generic", "generic"
    if method.can_make_draft:
        return "ready", "ok"
    if method.id in partial_ids:
        return "partial", "warn"
    return "parameters", "param"


def automotive_nodes(standards, methods: dict, partial_ids,
                     generic: dict[str, tuple[str, ...]] | None = None) -> dict:
    """``generic``: standard id -> generic test-family method ids (no extracted methods)."""
    generic = generic or {}
    generic_ids = frozenset(i for ids in generic.values() for i in ids)
    categories: dict[str, list] = {}
    for record in standards:
        categories.setdefault(record.category or "Other", []).append(record)
    cat_nodes = []
    for index, (category, records) in enumerate(sorted(categories.items())):
        std_nodes = []
        for record in records:
            leaves = []
            for method_id in record.method_ids or generic.get(record.id, ()):
                method = methods.get(method_id)
                if method is None:
                    continue
                badge, tone = method_status(method, partial_ids, generic_ids)
                leaves.append({"id": method_node_id(record.id, method_id),
                               "label": (method.method if method_id in generic_ids
                                         else f"{method_id} · {method.method}"),
                               "kind": "method", "icon": lucide_icon("thermostat"),
                               "tone": tone, "badge": badge})
            std_nodes.append({"id": "std:" + record.id, "label": record.standard,
                              "kind": "standard", "icon": lucide_icon("menu_book"), "tone": "folder",
                              "badge": str(len(leaves)) if leaves else "no methods",
                              "children": leaves})
        cat_nodes.append({"id": f"cat:{index}", "label": category, "kind": "category",
                          "icon": lucide_icon("folder"), "tone": "folder",
                          "badge": str(len(records)), "children": std_nodes})
    return {"id": AUTO_ROOT, "label": AUTO_LABEL, "kind": "auto-root",
            "icon": lucide_icon("science"), "tone": "root", "badge": str(len(standards)),
            "children": cat_nodes}


def index_nodes(roots: list[dict]) -> tuple[dict[str, dict], dict[str, str]]:
    """node_id -> node, node_id -> parent node_id."""
    by_id: dict[str, dict] = {}
    parent: dict[str, str] = {}

    def walk(node: dict, up: str | None) -> None:
        by_id[node["id"]] = node
        if up is not None:
            parent[node["id"]] = up
        for child in node.get("children", ()):
            walk(child, node["id"])

    for root in roots:
        walk(root, None)
    return by_id, parent


def node_path(node_id: str, by_id: dict, parent: dict) -> list[str]:
    labels = []
    cursor: str | None = node_id
    while cursor is not None and cursor in by_id:
        labels.append(by_id[cursor]["label"])
        cursor = parent.get(cursor)
    return labels[::-1]


def folder_choices(folders, *, exclude_subtree_of: str | None = None) -> dict[str, str]:
    """Move targets: '' = top level, else folder_id -> 'Profile Library › A › B'."""
    by_id = {f.folder_id: f for f in folders}

    def path(folder) -> list[str]:
        names, seen = [], set()
        while folder is not None and folder.folder_id not in seen:
            seen.add(folder.folder_id)
            names.append(folder.name)
            folder = by_id.get(folder.parent_id)
        return names[::-1]

    def inside(folder) -> bool:
        seen = set()
        while folder is not None and folder.folder_id not in seen:
            if folder.folder_id == exclude_subtree_of:
                return True
            seen.add(folder.folder_id)
            folder = by_id.get(folder.parent_id)
        return False

    options = {"": LIB_LABEL + " (top level)"}
    for folder in sorted(folders, key=lambda f: [n.casefold() for n in path(f)]):
        if exclude_subtree_of is not None and inside(folder):
            continue
        options[folder.folder_id] = " › ".join([LIB_LABEL, *path(folder)])
    return options


def add_search_keys(roots: list[dict]) -> list[dict]:
    """Give every node its full path as filter text, so filtering by a folder or
    standard name also shows everything inside it."""
    def walk(node: dict, path: str) -> None:
        here = f"{path} {node['label']}".strip()
        node["search"] = here.casefold()
        for child in node.get("children", ()):
            walk(child, here)
    for root in roots:
        walk(root, "")
    return roots
