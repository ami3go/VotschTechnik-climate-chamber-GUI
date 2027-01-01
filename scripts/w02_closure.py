"""W02 air-gap dependency closure: hash-locked, platform-pinned, offline-installable.

An unsigned hash list is not an authenticated release (see
``scripts/w02_release.py``). This module is the other half of that story: it
produces and verifies the *complete* transitive dependency closure of the
frozen Windows runtime, pinned by SHA-256, so that the target can be installed
with no index access and no runtime download.

Design rules that follow from the W02 release ledger
(``docs/W02_OFFLINE_RELEASE.md``):

* The closure is resolved **natively on the target platform**. Cross-platform
  marker evaluation (``pip --platform``) evaluates environment markers against
  the *build* interpreter, which silently produces a wrong closure on Windows
  (for example a Linux-only ``uvloop`` dependency). A wrong closure is worse
  than no closure, so the tool refuses to resolve for a foreign platform.
* Every artifact is a wheel. An sdist would require a compiler on the target
  and cannot be hash-verified after a build, so sdists are refused.
* Every artifact is pinned by SHA-256. A closure entry without a hash is
  refused: an unhashed entry is exactly the gap this package exists to close.
* The closure file is pip ``--require-hashes`` compatible so the *same* file
  proves the offline installation.
* The runtime SBOM is derived from the **closure**, never from the build
  environment. A build host contains build-only tools (PyInstaller, pip,
  setuptools) that are not shipped, and a SBOM of those is not a runtime
  inventory.

This is build-host tooling. It never connects to a chamber, never enables
physical I/O and never certifies a release: the disconnected clean-Windows
acceptance, the site publisher key and the independent review remain OPEN
(Stage 2 S2-04 and the W02 release ledger).
"""
from __future__ import annotations

import argparse
import csv
import hashlib
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import zipfile
from dataclasses import dataclass
from pathlib import Path

SCHEMA = 1
LOCK_NAME = "requirements-w02-runtime.lock"
MANIFEST_NAME = "w02-closure-manifest.json"

#: Supported closure targets. A target is
#: ``(platform tags, python tag, interpreter platform, target environment)``.
#: The environment is the one the closure's markers are evaluated against; it
#: is never the build host's environment.
TARGETS: dict[str, tuple[tuple[str, ...], str, str, dict[str, str]]] = {
    "win_amd64-cp312": (("win_amd64",), "cp312", "win32", {
        "implementation_name": "cpython",
        "implementation_version": "3.12.0",
        "os_name": "nt",
        "platform_machine": "AMD64",
        "platform_python_implementation": "CPython",
        "platform_release": "",
        "platform_system": "Windows",
        "platform_version": "",
        "python_full_version": "3.12.0",
        "python_version": "3.12",
        "sys_platform": "win32",
    }),
    "win_amd64-cp310": (("win_amd64",), "cp310", "win32", {
        "implementation_name": "cpython",
        "implementation_version": "3.10.0",
        "os_name": "nt",
        "platform_machine": "AMD64",
        "platform_python_implementation": "CPython",
        "platform_release": "",
        "platform_system": "Windows",
        "platform_version": "",
        "python_full_version": "3.10.0",
        "python_version": "3.10",
        "sys_platform": "win32",
    }),
    "linux_x86_64-cp312": (("manylinux", "linux"), "cp312", "linux", {
        "implementation_name": "cpython",
        "implementation_version": "3.12.0",
        "os_name": "posix",
        "platform_machine": "x86_64",
        "platform_python_implementation": "CPython",
        "platform_release": "",
        "platform_system": "Linux",
        "platform_version": "",
        "python_full_version": "3.12.0",
        "python_version": "3.12",
        "sys_platform": "linux",
    }),
}

_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
_VERSION = re.compile(r"^[A-Za-z0-9][A-Za-z0-9.+!_-]{0,63}$")
_SHA256 = re.compile(r"^[0-9a-f]{64}$")
# pip wheel filename: name-version(-build)?-pytag-abitag-platformtag.whl
_WHEEL = re.compile(
    r"^(?P<name>[A-Za-z0-9][A-Za-z0-9._-]*)-(?P<version>[A-Za-z0-9][A-Za-z0-9.+!_]*)"
    r"(-(?P<build>[0-9][A-Za-z0-9._]*))?"
    r"-(?P<python>[A-Za-z0-9_.]+)-(?P<abi>[A-Za-z0-9_.]+)-(?P<platform>[A-Za-z0-9_.]+)\.whl$"
)


class ClosureError(ValueError):
    """A closure defect that must fail closed, never be warned about."""


@dataclass(frozen=True)
class Artifact:
    """One pinned wheel in the closure."""

    name: str
    version: str
    filename: str
    sha256: str
    url: str
    requires_python: str
    license: str

    @property
    def requirement(self) -> str:
        return f"{self.name}=={self.version}"


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as source:
        for block in iter(lambda: source.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def canonical_sha256(path: Path) -> str:
    """SHA-256 over the LF-normalized bytes of a text file.

    Git checks text files out with CRLF on Windows and LF elsewhere, so the
    raw bytes of the same tracked file differ per platform. A closure that
    records a platform-dependent digest of its own input could never be
    reproduced on another host, so the digest is taken over the canonical
    line endings.
    """
    digest = hashlib.sha256()
    with path.open("rb") as source:
        for block in iter(lambda: source.read(1024 * 1024), b""):
            digest.update(block.replace(b"\r\n", b"\n"))
    return digest.hexdigest()


def _normalise(name: str) -> str:
    """PEP 503 normalization, used only to compare names."""
    return re.sub(r"[-_.]+", "-", name).lower()


# --------------------------------------------------------------------------
# Lock file
# --------------------------------------------------------------------------

def render_lock(artifacts: list[Artifact], *, target: str, python_version: str,
                requirements_sha256: str) -> str:
    """Render a pip ``--require-hashes`` compatible, fully pinned closure."""
    lines = [
        "# W02 frozen runtime dependency closure - generated, do not hand-edit.",
        "#",
        "# Install offline with:",
        "#   pip install --no-index --find-links <wheelhouse> --require-hashes \\",
        "#       --target <target-dir> -r " + LOCK_NAME,
        "#",
        f"# target: {target}  python: {python_version}",
        f"# requirements sha256: {requirements_sha256}",
        "# Every entry is a wheel pinned by SHA-256. Build on the target platform.",
        "",
    ]
    for artifact in sorted(artifacts, key=lambda item: _normalise(item.name)):
        lines.append(f"{artifact.requirement} \\")
        lines.append(f"    --hash=sha256:{artifact.sha256}")
    return "\n".join(lines) + "\n"


def parse_lock(text: str) -> list[tuple[str, str, str]]:
    """Parse the closure file into ``(name, version, sha256)`` triples.

    Strict by design: an unpinned requirement, a missing hash, a duplicate
    entry or an unexpected token is a refusal, not a warning.
    """
    entries: list[tuple[str, str, str]] = []
    seen: set[str] = set()
    pending: tuple[str, str] | None = None
    for number, raw in enumerate(text.splitlines(), start=1):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if pending is not None:
            match = re.fullmatch(r"--hash=sha256:([0-9a-f]{64})", line)
            if match is None:
                raise ClosureError(f"line {number}: malformed hash line")
            entries.append((pending[0], pending[1], match.group(1)))
            pending = None
            continue
        match = re.fullmatch(r"([A-Za-z0-9][A-Za-z0-9._-]*)==([A-Za-z0-9][A-Za-z0-9.+!_]*)"
                             r"(?:\s*\\\s*)?", line)
        if match is None:
            raise ClosureError(f"line {number}: requirement is not pinned with '=='")
        name, version = match.group(1), match.group(2)
        if not _NAME.match(name):
            raise ClosureError(f"line {number}: invalid distribution name")
        if not _VERSION.match(version):
            raise ClosureError(f"line {number}: invalid version")
        key = _normalise(name)
        if key in seen:
            raise ClosureError(f"line {number}: duplicate distribution {name}")
        seen.add(key)
        pending = (name, version)
    if pending is not None:
        raise ClosureError("closure entry without a hash: " + pending[0])
    if not entries:
        raise ClosureError("closure file is empty")
    return entries


# --------------------------------------------------------------------------
# Wheel handling
# --------------------------------------------------------------------------

def wheel_metadata_text(path: Path) -> str:
    """The raw core metadata of a wheel, without installing it."""
    with zipfile.ZipFile(path) as archive:
        # Some build tools (notably setuptools) vendor other distributions,
        # including their own nested ``*.dist-info/METADATA`` files.  Only
        # the wheel's top-level metadata directory describes this artifact.
        names = [name for name in archive.namelist()
                 if name.count("/") == 1 and name.endswith(".dist-info/METADATA")]
        if len(names) != 1:
            raise ClosureError("wheel has no unique .dist-info/METADATA: " + path.name)
        with archive.open(names[0]) as handle:
            return handle.read().decode("utf-8", "replace")


def wheel_metadata(path: Path) -> dict[str, str]:
    """Read the core metadata of a wheel without installing it.

    The headers end at the first *empty* line; a whitespace-only line is a
    folded continuation of the previous field, so a folded license text does
    not hide the fields that follow it.
    """
    fields: dict[str, str] = {}
    for line in wheel_metadata_text(path).splitlines():
        if not line:
            break  # headers end at the first empty line
        if ":" in line:
            key, _, value = line.partition(":")
            fields.setdefault(key.strip().lower(), value.strip())
    return fields


def wheel_license(path: Path) -> str:
    """Best-effort declared license, from the wheel metadata or classifiers."""
    raw = wheel_metadata_text(path)
    fields = wheel_metadata(path)
    expression = fields.get("license-expression", "").strip()
    if expression:
        return expression
    declared = fields.get("license", "").strip()
    if declared and declared.lower() != "unknown":
        return declared
    classifiers: list[str] = []
    for line in raw.splitlines():
        if not line:
            break
        if line.lower().startswith("classifier: license ::"):
            value = line.split("::", 1)[1].strip()
            if value and value not in classifiers:
                classifiers.append(value)
    if classifiers:
        return "; ".join(classifiers)
    return "NOASSERTION"


def parse_wheel_filename(filename: str) -> tuple[str, str, str, str, str]:
    """Return ``(name, version, python tag, abi tag, platform tag)``."""
    match = _WHEEL.match(filename)
    if match is None:
        raise ClosureError("not a wheel filename: " + filename)
    return (match.group("name"), match.group("version"), match.group("python"),
            match.group("abi"), match.group("platform"))


def _platform_component_allowed(component: str, allowed: tuple[str, ...]) -> bool:
    """A platform tag may be compound (``manylinux1_x86_64.manylinux_2_28``).

    Every component must be acceptable for the target, so a Linux artifact can
    never satisfy a Windows closure.
    """
    for tag in allowed:
        if component == tag or component.startswith(tag):
            return True
    return False


def _cp_tag(tag: str) -> tuple[int, int] | None:
    """``cp312`` -> ``(3, 12)``; ``None`` for a non-CPython tag."""
    match = re.fullmatch(r"cp(\d)(\d+)", tag)
    if match is None:
        return None
    return int(match.group(1)), int(match.group(2))


def require_native_target(target: str, *, host_platform: str | None = None) -> None:
    """Refuse to resolve a closure for a platform this host is not.

    pip evaluates environment markers against the running interpreter, so a
    cross-platform resolution silently produces the wrong closure (a Windows
    build would pick up a Linux-only dependency). A wrong closure is worse
    than no closure, so the resolution must happen natively.
    """
    if target not in TARGETS:
        raise ClosureError("unsupported target: " + target)
    host = sys.platform if host_platform is None else host_platform
    native = TARGETS[target][2]
    if host != native:
        raise ClosureError(
            "the closure must be resolved natively on the target platform; "
            f"this host is {host}, not {native}")


def target_environment(target: str) -> dict[str, str]:
    """The environment the closure's markers are evaluated against."""
    if target not in TARGETS:
        raise ClosureError("unsupported target: " + target)
    return dict(TARGETS[target][3])


# Distributions reviewed as publishing platform-specific but
# interpreter-independent ``py3-none-<platform>`` wheels (native helper
# executables, no CPython extension modules).  Extend only after review.
PLATFORM_PY3_NONE_ALLOWLIST = frozenset({"pyinstaller"})


def check_wheel_platform(filename: str, *, platform_tags: tuple[str, ...],
                         python_tag: str) -> None:
    """Refuse a wheel that does not belong to the pinned target.

    A pure-Python wheel (``py3-none-any``) is platform independent and belongs
    to every target; it is accepted with its own tag rules. Any other wheel
    must match the pinned interpreter and platform, so a Linux or a
    different-Python artifact can never enter the closure. The stable ABI
    (``abi3``) is accepted for an interpreter at or above the wheel's floor,
    because that is exactly what the stable ABI guarantees.
    """
    wheel_name, _, wheel_python, wheel_abi, wheel_platform = parse_wheel_filename(filename)
    if wheel_platform == "any":
        if wheel_abi != "none":
            raise ClosureError(
                f"{filename}: pure-Python wheel must use the 'none' ABI tag")
        if wheel_python not in ("py3", "py2.py3"):
            raise ClosureError(
                f"{filename}: unsupported pure-Python tag {wheel_python}")
        return
    components = wheel_platform.split(".")
    if not all(_platform_component_allowed(part, platform_tags)
               for part in components):
        raise ClosureError(
            f"{filename}: platform tag {wheel_platform!r} is not one of "
            + ", ".join(repr(tag) for tag in platform_tags))
    # Platform-specific wheels may still contain interpreter-independent
    # Python plus native executables/data (PyInstaller publishes exactly
    # ``py3-none-win_amd64``).  The platform was checked above.  This is a
    # reviewed per-distribution exception, never a blanket rule: any other
    # ``py3-none-<platform>`` wheel could carry interpreter-specific native
    # code that the python/ABI check below exists to catch.
    if wheel_abi == "none" and wheel_python in ("py3", "py2.py3"):
        if _normalise(wheel_name) in PLATFORM_PY3_NONE_ALLOWLIST:
            return
        raise ClosureError(
            f"{filename}: interpreter-independent platform wheel is not a "
            "reviewed exception")
    if wheel_abi == python_tag:
        if wheel_python != python_tag:
            raise ClosureError(
                f"{filename}: python tag {wheel_python} does not match "
                f"the pinned {python_tag}")
        return
    if wheel_abi == "abi3":
        floor = _cp_tag(wheel_python)
        target = _cp_tag(python_tag)
        if floor is None or target is None or floor > target:
            raise ClosureError(
                f"{filename}: stable-ABI wheel requires CPython "
                f"{wheel_python} or newer, not {python_tag}")
        return
    raise ClosureError(
        f"{filename}: python/abi tags {wheel_python}-{wheel_abi} "
        f"are not {python_tag}")


# --------------------------------------------------------------------------
# Wheelhouse verification
# --------------------------------------------------------------------------

def verify_wheelhouse(entries: list[tuple[str, str, str]], wheelhouse: Path, *,
                       platform_tags: tuple[str, ...], python_tag: str) -> None:
    """Fail closed unless the wheelhouse is exactly the locked closure.

    Detects a damaged wheel (hash mismatch), a missing wheel and an extra
    file. An extra file is a refusal, not a warning: an unverified artifact in
    the closure directory is exactly what an air-gap install must not accept.
    """
    if not wheelhouse.is_dir():
        raise ClosureError("wheelhouse directory is missing: " + str(wheelhouse))
    digests: dict[str, str] = {}
    wheels: dict[tuple[str, str], str] = {}
    unexpected: list[str] = []
    for path in sorted(wheelhouse.iterdir()):
        if not path.is_file():
            continue
        if not path.name.endswith(".whl"):
            unexpected.append(path.name)
            continue
        check_wheel_platform(path.name, platform_tags=platform_tags,
                             python_tag=python_tag)
        name, version, _, _, _ = parse_wheel_filename(path.name)
        key = (_normalise(name), version)
        if key in wheels:
            raise ClosureError(
                "duplicate artifact for " + name + "==" + version + ": "
                + wheels[key] + " and " + path.name)
        wheels[key] = path.name
        digests[path.name] = sha256_file(path)
    missing: list[str] = []
    damaged: list[str] = []
    matched: set[str] = set()
    for name, version, digest in entries:
        filename = wheels.get((_normalise(name), version))
        if filename is None:
            missing.append(name + "==" + version)
            continue
        matched.add(filename)
        if digests[filename] != digest:
            damaged.append(filename)
    extra = sorted(set(wheels.values()) - matched) + unexpected
    if missing or extra or damaged:
        raise ClosureError(
            "wheelhouse does not match the closure: "
            f"missing={missing} unexpected={extra} damaged={damaged}")


# --------------------------------------------------------------------------
# Closure completeness
# --------------------------------------------------------------------------

def _requirement_fields(metadata_text: str) -> list[str]:
    """The ``Requires-Dist`` values of a wheel's core metadata.

    The headers end at the first *empty* line. A line that only holds
    whitespace is a folded continuation of the previous field (a license
    text, for example) and must not be mistaken for the end of the headers.
    """
    fields: list[str] = []
    for line in metadata_text.splitlines():
        if not line:
            break  # the metadata headers end at the first empty line
        if line.lower().startswith("requires-dist:"):
            fields.append(line.split(":", 1)[1].strip())
    return fields


def _marker_applies(marker: object, environment: dict[str, str],
                    extra: str) -> bool:
    """Evaluate a requirement marker against the target environment."""
    from packaging.markers import Marker
    if marker is None:
        return True
    if isinstance(marker, str):
        if not marker.strip():
            return True
        parsed = Marker(marker)
    else:
        parsed = marker
    context = dict(environment)
    context["extra"] = extra
    return bool(parsed.evaluate(context))


def closure_dependencies(artifacts: list[Artifact], wheelhouse: Path, *,
                         target: str) -> dict[str, list[tuple[object, str]]]:
    """Map each closure member to the requirements it actually imposes.

    Returns ``{distribution: [(requirement, dependent)]}`` for the
    requirements that apply to the *target* environment, including the
    dependencies behind the extras other members request.
    """
    from packaging.requirements import Requirement

    environment = target_environment(target)
    members = {_normalise(artifact.name): artifact for artifact in artifacts}
    # Which extras does each member need? A member's extra dependencies are
    # only real when somebody asks for that extra.
    wanted_extras: dict[str, set[str]] = {key: set() for key in members}
    for artifact in artifacts:
        metadata = wheel_metadata_text(wheelhouse / artifact.filename)
        for raw in _requirement_fields(metadata):
            requirement = Requirement(raw)
            owner = _normalise(requirement.name)
            if owner in members:
                wanted_extras[owner].update(requirement.extras)
    dependencies: dict[str, list[tuple[object, str]]] = {}
    for artifact in artifacts:
        key = _normalise(artifact.name)
        metadata = wheel_metadata_text(wheelhouse / artifact.filename)
        applied: list[tuple[object, str]] = []
        for raw in _requirement_fields(metadata):
            requirement = Requirement(raw)
            candidates = sorted(wanted_extras.get(key, set())) + [""]
            if not any(_marker_applies(requirement.marker, environment, extra)
                       for extra in candidates):
                continue
            applied.append((requirement, artifact.name))
        dependencies[artifact.name] = applied
    return dependencies


def verify_closure_complete(artifacts: list[Artifact], wheelhouse: Path, *,
                             target: str) -> None:
    """Fail closed unless every requirement of the closure is inside it.

    pip resolves the *index* closure correctly, but a vendored wheel that is
    added afterwards carries its own requirements. A closure that misses one
    of them installs on a connected machine and fails on a disconnected one.
    This check is what makes the word "complete" mean something.
    """
    from packaging.utils import canonicalize_name

    members = {canonicalize_name(artifact.name): artifact for artifact in artifacts}
    missing: list[str] = []
    unsatisfied: list[str] = []
    for _dependent, applied in closure_dependencies(
            artifacts, wheelhouse, target=target).items():
        for requirement, dependent in applied:
            key = canonicalize_name(requirement.name)
            member = members.get(key)
            if member is None:
                missing.append(f"{dependent} requires {requirement.name}")
                continue
            if requirement.specifier and not requirement.specifier.contains(
                    member.version, prereleases=True):
                unsatisfied.append(
                    f"{dependent} requires {requirement.name}"
                    f"{requirement.specifier} but the closure has {member.version}")
    if missing:
        raise ClosureError(
            "the closure is incomplete: " + "; ".join(sorted(set(missing))))
    if unsatisfied:
        raise ClosureError(
            "the closure does not satisfy its own requirements: "
            + "; ".join(sorted(set(unsatisfied))))


def verify_manifest(artifacts: list[Artifact], manifest_path: Path) -> None:
    """Check a closure manifest against the artifacts it claims to describe."""
    payload = json.loads(manifest_path.read_text(encoding="utf-8"))
    if payload.get("schema") != SCHEMA:
        raise ClosureError("unsupported closure manifest schema")
    recorded = payload.get("artifacts")
    if not isinstance(recorded, list) or not recorded:
        raise ClosureError("closure manifest has no artifacts")
    claimed = {item["filename"]: item for item in recorded}
    for artifact in artifacts:
        item = claimed.get(artifact.filename)
        if item is None:
            raise ClosureError("closure manifest omits " + artifact.filename)
        if item.get("sha256") != artifact.sha256:
            raise ClosureError("closure manifest hash mismatch: " + artifact.filename)
        if _normalise(str(item.get("name", ""))) != _normalise(artifact.name):
            raise ClosureError("closure manifest name mismatch: " + artifact.filename)


# --------------------------------------------------------------------------
# Runtime SBOM and license inventory
# --------------------------------------------------------------------------

def render_sbom(artifacts: list[Artifact], *, version: str, target: str,
                python_version: str) -> dict:
    """CycloneDX 1.5 inventory of the *runtime closure*.

    The scope property says so explicitly: this is the locked runtime closure
    of the frozen application, not the build host's environment.
    """
    components = []
    for artifact in sorted(artifacts, key=lambda item: _normalise(item.name)):
        component = {
            "type": "library",
            "name": artifact.name,
            "version": artifact.version,
            "bom-ref": f"w02-runtime:{_normalise(artifact.name)}:{artifact.version}",
            "purl": f"pkg:pypi/{_normalise(artifact.name)}@{artifact.version}",
            "hashes": [{"alg": "SHA-256", "content": artifact.sha256}],
        }
        if artifact.license and artifact.license != "NOASSERTION":
            component["licenses"] = [{"license": {"name": artifact.license}}]
        if artifact.requires_python:
            component["properties"] = [
                {"name": "w02:requires-python", "value": artifact.requires_python}]
        components.append(component)
    return {
        "bomFormat": "CycloneDX",
        "specVersion": "1.5",
        "version": 1,
        "metadata": {
            "component": {
                "type": "application",
                "name": "ClimateChamber-Web-Windows-x64",
                "version": version,
            },
            "properties": [
                {"name": "w02:inventory-scope",
                 "value": "locked-runtime-closure"},
                {"name": "w02:target", "value": target},
                {"name": "w02:python", "value": python_version},
            ],
        },
        "components": components,
    }


def render_license_rows(artifacts: list[Artifact]) -> list[tuple[str, str, str, str]]:
    """License inventory of the runtime closure.

    ``approval`` stays ``REVIEW_REQUIRED`` for every row. This tool cannot
    approve a license for redistribution; only a qualified reviewer and the
    site release register can do that.
    """
    rows = []
    for artifact in sorted(artifacts, key=lambda item: _normalise(item.name)):
        rows.append((artifact.name, artifact.version, artifact.license or "NOASSERTION",
                     "REVIEW_REQUIRED"))
    return rows


# --------------------------------------------------------------------------
# Build (connected build host only)
# --------------------------------------------------------------------------

def _pip_run(arguments: list[str], *, cwd: Path | None = None) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, "-m", "pip", *arguments],
        cwd=str(cwd) if cwd else None, capture_output=True, text=True, check=False,
    )


def resolve_closure(requirements: Path, *, python_version: str,
                    extra_requirements: list[str] | None = None) -> list[dict]:
    """Resolve the runtime closure with pip and return the install report.

    Runs natively on the target interpreter: pip evaluates environment markers
    against the running interpreter, so a foreign-platform resolution would
    silently produce the wrong closure.
    """
    with tempfile.TemporaryDirectory(prefix="w02-closure-") as scratch:
        report = Path(scratch) / "resolution.json"
        source = requirements
        if extra_requirements:
            # The requirements of a vendored wheel are resolved with the rest
            # of the closure; otherwise they would be missing from the
            # offline installation.
            source = Path(scratch) / "requirements.txt"
            source.write_text(
                requirements.read_text(encoding="utf-8")
                + "".join("\n" + item + "\n" for item in extra_requirements),
                encoding="utf-8")
        completed = _pip_run([
            "install", "--dry-run", "--ignore-installed", "--report", str(report),
            "--only-binary=:all:", "--no-cache-dir", "-r", str(source),
        ])
        if completed.returncode != 0 or not report.exists():
            raise ClosureError(
                "pip could not resolve the runtime closure: "
                + (completed.stderr.strip()[-2000:] or "no report produced"))
        return json.loads(report.read_text(encoding="utf-8")).get("install", [])


def vcs_pins(requirements: Path) -> list[tuple[str, str, str]]:
    """Extract the ``name @ git+url@commit`` pins of a requirements file.

    The external Votsch driver is not distributed on an index, so its exact
    revision has to be read from the same pinned requirements file the
    application uses. One pin, one source of truth.
    """
    pins: list[tuple[str, str, str]] = []
    for raw in requirements.read_text(encoding="utf-8").splitlines():
        line = raw.split("#", 1)[0].strip()
        if not line or "@" not in line:
            continue
        name, _, rest = line.partition("@")
        rest = rest.strip()
        if not rest.startswith("git+"):
            continue
        url, _, commit = rest.rpartition("@")
        if not url or not re.fullmatch(r"[0-9a-f]{7,40}", commit):
            raise ClosureError("unreadable VCS pin: " + raw)
        pins.append((name.strip(), url.strip(), commit))
    return pins


def _git(arguments: list[str], *, cwd: Path | None = None) -> str:
    completed = subprocess.run(["git", *arguments], cwd=str(cwd) if cwd else None,
                               capture_output=True, text=True, check=False)
    if completed.returncode != 0:
        raise ClosureError("git " + " ".join(arguments) + " failed: "
                           + completed.stderr.strip()[-1000:])
    return completed.stdout.strip()


def build_vcs_wheel(name: str, url: str, commit: str, workdir: Path) -> tuple[Path, str]:
    """Build a pinned VCS dependency into a reproducible wheel.

    The wheel is built with ``SOURCE_DATE_EPOCH`` set to the pinned commit's
    timestamp and without build isolation, so the same pinned revision and
    the same pinned build backend always produce the same bytes - and
    therefore the same SHA-256 in the closure.
    """
    source = workdir / ("src-" + re.sub(r"[^A-Za-z0-9]+", "-", name))
    wheels = workdir / ("wheel-" + re.sub(r"[^A-Za-z0-9]+", "-", name))
    # pip writes VCS requirements as "git+<url>"; git itself wants the plain
    # URL. The recorded provenance keeps the pip spelling.
    clone_url = url[len("git+"):] if url.startswith("git+") else url
    _git(["clone", "--quiet", "--no-checkout", clone_url, str(source)])
    _git(["-C", str(source), "checkout", "--quiet", commit])
    epoch = _git(["-C", str(source), "log", "-1", "--format=%ct", commit])
    if not epoch.isdigit():
        raise ClosureError("could not read the commit timestamp of " + commit)
    environment = dict(os.environ)
    environment["SOURCE_DATE_EPOCH"] = epoch
    completed = subprocess.run(
        [sys.executable, "-m", "pip", "wheel", "--no-deps", "--no-cache-dir",
         "--no-build-isolation", "--wheel-dir", str(wheels), str(source)],
        capture_output=True, text=True, check=False, env=environment)
    produced = sorted(wheels.glob("*.whl")) if wheels.is_dir() else []
    if completed.returncode != 0 or len(produced) != 1:
        raise ClosureError(
            "could not build a reproducible wheel for " + name + ": "
            + (completed.stderr.strip()[-1500:] or "no wheel produced"))
    return produced[0], f"{url}@{commit}"


def local_wheel_requirements(path: Path, *, target: str) -> list[str]:
    """The runtime requirements a vendored wheel imposes on the target.

    A vendored wheel (the external Votsch driver) is not on an index, so pip
    cannot resolve its dependencies for us. They are read from the wheel's
    own metadata and resolved with the rest of the closure, otherwise the
    offline installation would fail on the disconnected target.
    """
    from packaging.requirements import Requirement

    environment = target_environment(target)
    requirements: list[str] = []
    for raw in _requirement_fields(wheel_metadata_text(path)):
        requirement = Requirement(raw)
        if not _marker_applies(requirement.marker, environment, ""):
            continue
        if requirement.extras:
            raise ClosureError(
                "a vendored wheel must not request extras: " + path.name)
        requirements.append(str(requirement))
    return requirements


def download_artifacts(report: list[dict], wheelhouse: Path, *,
                       platform_tags: tuple[str, ...], python_tag: str) -> list[Artifact]:
    """Download every resolved wheel into the wheelhouse and verify it."""
    wheelhouse.mkdir(parents=True, exist_ok=True)
    artifacts: list[Artifact] = []
    for item in sorted(report, key=lambda entry: _normalise(entry["metadata"]["name"])):
        url = item["download_info"]["url"]
        expected = item["download_info"].get("archive_info", {}).get("hashes", {})
        digest = expected.get("sha256", "")
        if not _SHA256.match(digest):
            raise ClosureError("resolved artifact has no sha256: " + url)
        filename = url.split("/")[-1].split("#")[0]
        if not filename.endswith(".whl"):
            raise ClosureError("resolved artifact is not a wheel: " + filename)
        check_wheel_platform(filename, platform_tags=platform_tags,
                             python_tag=python_tag)
        target = wheelhouse / filename
        completed = _pip_run(["download", "--no-deps", "--no-cache-dir",
                               "--dest", str(wheelhouse), url])
        if completed.returncode != 0 or not target.exists():
            raise ClosureError("could not download " + url + ": "
                               + completed.stderr.strip()[-1000:])
        actual = sha256_file(target)
        if actual != digest:
            target.unlink(missing_ok=True)
            raise ClosureError("downloaded artifact hash mismatch: " + filename)
        fields = wheel_metadata(target)
        artifacts.append(Artifact(
            name=str(fields.get("name", "")),
            version=str(fields.get("version", "")),
            filename=filename,
            sha256=actual,
            url=url,
            requires_python=str(fields.get("requires-python", "")),
            license=wheel_license(target),
        ))
    return artifacts




# --------------------------------------------------------------------------
# Reconstruct an already reviewed closure without resolving latest versions
# --------------------------------------------------------------------------

def reviewed_artifacts(requirements: Path, lock: Path, manifest: Path, *,
                       target: str, vcs_sources: list[Path]) -> tuple[list[Artifact], dict[str, tuple[str, str, str]]]:
    """Validate the committed closure before downloading any dependencies.

    A normal pip re-resolution changes whenever unpinned transitive packages
    publish new releases. That must never drive a release build: use exactly
    the artifact URLs and hashes already reviewed in the committed manifest.
    """
    if target not in TARGETS:
        raise ClosureError("unsupported closure target: " + target)
    try:
        payload = json.loads(manifest.read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError) as exc:
        raise ClosureError("reviewed closure manifest unreadable") from exc
    platform_tags, python_tag, _native, _env = TARGETS[target]
    if not isinstance(payload, dict) or payload.get("schema") != SCHEMA:
        raise ClosureError("reviewed closure has unsupported schema")
    if (payload.get("target") != target
            or payload.get("python_tag") != python_tag
            or payload.get("platform") != list(platform_tags)):
        raise ClosureError("reviewed closure target/platform mismatch")
    if (payload.get("requirements") != requirements.name
            or payload.get("requirements_sha256") != canonical_sha256(requirements)):
        raise ClosureError("reviewed closure was not built from current requirements")
    entries = parse_lock(lock.read_text(encoding="utf-8"))
    locked = {(_normalise(name), version): digest for name, version, digest in entries}
    records = payload.get("artifacts")
    if not isinstance(records, list) or len(records) != len(entries):
        raise ClosureError("reviewed manifest and lock have different artifact counts")

    from urllib.parse import urlsplit

    pins: dict[str, tuple[str, str, str]] = {}
    for source in vcs_sources:
        for name, url, commit in vcs_pins(source):
            ref = f"{url}@{commit}"
            if ref in pins:
                raise ClosureError("duplicate vendored pin: " + ref)
            pins[ref] = (name, url, commit)

    artifacts: list[Artifact] = []
    seen_filenames: set[str] = set()
    seen_requirements: set[tuple[str, str]] = set()
    used_pins: set[str] = set()
    for item in records:
        if not isinstance(item, dict):
            raise ClosureError("invalid reviewed artifact record")
        for key in ("name", "version", "filename", "sha256", "url"):
            if not isinstance(item.get(key), str) or not item[key]:
                raise ClosureError("reviewed artifact has invalid " + key)
        artifact = Artifact(
            name=item["name"], version=item["version"], filename=item["filename"],
            sha256=item["sha256"], url=item["url"],
            requires_python=str(item.get("requires_python", "")),
            license=str(item.get("license", "")),
        )
        if not _SHA256.fullmatch(artifact.sha256):
            raise ClosureError("reviewed artifact digest is invalid")
        if artifact.filename in seen_filenames:
            raise ClosureError("duplicate reviewed artifact filename")
        seen_filenames.add(artifact.filename)
        wheel_name, wheel_version, _py, _abi, _plat = parse_wheel_filename(
            artifact.filename)
        key = (_normalise(artifact.name), artifact.version)
        if (key in seen_requirements
                or _normalise(wheel_name) != key[0]
                or wheel_version != artifact.version
                or locked.get(key) != artifact.sha256):
            raise ClosureError("reviewed manifest and lock disagree: " + artifact.filename)
        seen_requirements.add(key)
        check_wheel_platform(artifact.filename, platform_tags=platform_tags,
                             python_tag=python_tag)
        if artifact.url.startswith("git+"):
            pin = pins.get(artifact.url)
            if pin is None or _normalise(pin[0]) != key[0]:
                raise ClosureError("vendored artifact lacks a matching pinned VCS source")
            used_pins.add(artifact.url)
        else:
            source_url = urlsplit(artifact.url)
            if (source_url.scheme != "https" or source_url.netloc != "files.pythonhosted.org"
                    or not source_url.path.startswith("/packages/")
                    or not source_url.path.endswith("/" + artifact.filename)
                    or source_url.query or source_url.fragment or source_url.username):
                raise ClosureError("reviewed wheel URL is not an exact trusted wheel URL")
        artifacts.append(artifact)
    if seen_requirements != set(locked) or used_pins != set(pins):
        raise ClosureError("reviewed artifacts and pinned inputs are incomplete")
    return artifacts, pins


def hydrate_reviewed_closure(requirements: Path, lock: Path, manifest: Path,
                             wheelhouse: Path, *, target: str,
                             vcs_sources: list[Path]) -> None:
    """Fetch only reviewed wheels, compare hashes, and prove offline closure.

    Never calls pip's dependency resolver. The only permitted VCS wheel must
    match the pinned external driver requirement and its reviewed wheel digest.
    """
    require_native_target(target)
    artifacts, pins = reviewed_artifacts(
        requirements, lock, manifest, target=target, vcs_sources=vcs_sources)
    wheelhouse.mkdir(parents=True, exist_ok=True)
    if any(wheelhouse.iterdir()):
        raise ClosureError("reviewed wheelhouse must begin empty")
    platform_tags, python_tag, _native, _env = TARGETS[target]
    entries = parse_lock(lock.read_text(encoding="utf-8"))
    with tempfile.TemporaryDirectory(prefix="w02-reviewed-") as scratch:
        workdir = Path(scratch)
        stage = workdir / "wheels"
        stage.mkdir()
        for index, artifact in enumerate(artifacts):
            destination = stage / artifact.filename
            if artifact.url.startswith("git+"):
                name, source_url, commit = pins[artifact.url]
                vcs_work = workdir / ("vcs-" + str(index))
                vcs_work.mkdir()
                wheel, provenance = build_vcs_wheel(name, source_url, commit, vcs_work)
                if wheel.name != artifact.filename or provenance != artifact.url:
                    raise ClosureError("vendored wheel differs from reviewed provenance")
                shutil.copyfile(wheel, destination)
            else:
                result = _pip_run([
                    "download", "--no-deps", "--no-cache-dir",
                    "--dest", str(stage), artifact.url,
                ])
                if result.returncode != 0 or not destination.is_file():
                    raise ClosureError("cannot fetch reviewed wheel: " + artifact.filename)
            actual_sha256 = sha256_file(destination)
            if actual_sha256 != artifact.sha256:
                raise ClosureError(
                    "reviewed wheel digest mismatch: " + artifact.filename
                    + "; actual sha256=" + actual_sha256)
            metadata = wheel_metadata(destination)
            if (_normalise(metadata.get("name", "")) != _normalise(artifact.name)
                    or metadata.get("version") != artifact.version):
                raise ClosureError("reviewed wheel metadata mismatch: " + artifact.filename)
        verify_wheelhouse(entries, stage, platform_tags=platform_tags,
                          python_tag=python_tag)
        verify_closure_complete(artifacts, stage, target=target)
        for artifact in artifacts:
            shutil.copyfile(stage / artifact.filename, wheelhouse / artifact.filename)
    verify_wheelhouse(entries, wheelhouse, platform_tags=platform_tags,
                      python_tag=python_tag)
    print(f"Reviewed closure hydrated: {len(artifacts)} pinned wheels -> {wheelhouse}")

def add_local_wheels(paths: list[Path], wheelhouse: Path, *,
                     platform_tags: tuple[str, ...], python_tag: str,
                     provenance: dict[str, str]) -> list[Artifact]:
    """Copy vendored wheels into the wheelhouse and record them."""
    artifacts: list[Artifact] = []
    for path in paths:
        if not path.is_file() or not path.name.endswith(".whl"):
            raise ClosureError("a vendored artifact must be a wheel file: " + str(path))
        check_wheel_platform(path.name, platform_tags=platform_tags,
                             python_tag=python_tag)
        fields = wheel_metadata(path)
        name = str(fields.get("name", ""))
        if not name:
            raise ClosureError("a vendored wheel has no Name metadata: " + path.name)
        destination = wheelhouse / path.name
        if destination.exists():
            raise ClosureError("duplicate vendored artifact: " + path.name)
        shutil.copyfile(path, destination)
        artifacts.append(Artifact(
            name=name,
            version=str(fields.get("version", "")),
            filename=path.name,
            sha256=sha256_file(destination),
            url=provenance.get(_normalise(name), "vendored:" + path.name),
            requires_python=str(fields.get("requires-python", "")),
            license=wheel_license(destination),
        ))
    return artifacts


def install_offline(wheelhouse: Path, lock: Path, target: Path) -> None:
    """Prove the closure installs with no index access at all.

    ``--no-index`` forbids the package index, ``--find-links`` restricts the
    source to the verified wheelhouse and ``--require-hashes`` makes pip
    reject any artifact whose SHA-256 does not match the lock. A missing or
    damaged wheel therefore fails the installation instead of silently
    reaching the network.
    """
    environment = dict(os.environ)
    environment.update({
        "PIP_NO_INDEX": "1",
        "PIP_NO_INPUT": "1",
        "PIP_DISABLE_PIP_VERSION_CHECK": "1",
        "PIP_RETRIES": "0",
        "PIP_TIMEOUT": "5",
    })
    completed = subprocess.run(
        [sys.executable, "-m", "pip", "install", "--no-index",
         "--find-links", str(wheelhouse), "--require-hashes",
         "--no-cache-dir", "--target", str(target), "-r", str(lock)],
        capture_output=True, text=True, check=False, env=environment,
    )
    if completed.returncode != 0:
        raise ClosureError("offline installation failed: "
                           + completed.stderr.strip()[-2000:])


# --------------------------------------------------------------------------
# Command line
# --------------------------------------------------------------------------

def _write(path: Path, payload: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(payload, encoding="utf-8", newline="\n")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="command", required=True)

    build = sub.add_parser("build", help="resolve and download the closure")
    build.add_argument("--requirements", type=Path, required=True)
    build.add_argument("--wheelhouse", type=Path, required=True)
    build.add_argument("--lock", type=Path, default=Path(LOCK_NAME))
    build.add_argument("--manifest", type=Path, default=Path(MANIFEST_NAME))
    build.add_argument("--target", default="win_amd64-cp312")
    build.add_argument("--version", default="0.0.0")
    build.add_argument("--local-wheel", action="append", default=[],
                       help="a vendored wheel that is not on an index "
                            "(for example the external Votsch driver)")
    build.add_argument("--local-provenance", action="append", default=[],
                       help="the recorded provenance of a vendored wheel, "
                            "as 'name=reference'")
    build.add_argument("--vcs-requirement", action="append", default=[],
                       type=Path,
                       help="a requirements file whose 'name @ git+url@commit' "
                            "pins are vendored into the closure")

    hydrate = sub.add_parser(
        "hydrate", help="download only the reviewed manifest artifacts (no resolution)")
    hydrate.add_argument("--requirements", type=Path, required=True)
    hydrate.add_argument("--vcs-requirement", action="append", type=Path, default=[])
    hydrate.add_argument("--wheelhouse", type=Path, required=True)
    hydrate.add_argument("--lock", type=Path, required=True)
    hydrate.add_argument("--manifest", type=Path, required=True)
    hydrate.add_argument("--target", default="win_amd64-cp312")

    verify = sub.add_parser("verify", help="verify a wheelhouse against a lock")
    verify.add_argument("--wheelhouse", type=Path, required=True)
    verify.add_argument("--lock", type=Path, required=True)
    verify.add_argument("--manifest", type=Path)
    verify.add_argument("--target", default="win_amd64-cp312")

    install = sub.add_parser("install", help="prove an offline installation")
    install.add_argument("--wheelhouse", type=Path, required=True)
    install.add_argument("--lock", type=Path, required=True)
    install.add_argument("--target-dir", type=Path, required=True)

    sbom = sub.add_parser("sbom", help="emit the runtime SBOM and licenses")
    sbom.add_argument("--lock", type=Path, required=True)
    sbom.add_argument("--manifest", type=Path, required=True)
    sbom.add_argument("--sbom-out", type=Path, required=True)
    sbom.add_argument("--licenses-out", type=Path, required=True)
    sbom.add_argument("--version", default="0.0.0")
    sbom.add_argument("--target", default="win_amd64-cp312")

    args = parser.parse_args(argv)

    if args.command == "build":
        if args.target not in TARGETS:
            raise ClosureError("unsupported target: " + args.target)
        platform_tags, python_tag, _native, _environment = TARGETS[args.target]
        # The wheelhouse holds artifacts only. The lock and the manifest
        # describe the closure and must not be mixed into it, or the closure
        # verification could never match the directory exactly.
        wheelhouse = args.wheelhouse.resolve()
        for described in (args.lock, args.manifest):
            resolved = described.resolve()
            if resolved == wheelhouse or wheelhouse in resolved.parents:
                raise ClosureError(
                    "the closure lock and manifest must not be written inside "
                    "the wheelhouse: " + str(described))
        require_native_target(args.target)
        vendored = [Path(item) for item in args.local_wheel]
        provenance = {}
        for item in args.local_provenance:
            name, _, reference = item.partition("=")
            if not name or not reference:
                raise ClosureError(
                    "--local-provenance must be 'name=reference': " + item)
            provenance[_normalise(name)] = reference
        extra_requirements: list[str] = []
        for path in vendored:
            if not path.is_file() or not path.name.endswith(".whl"):
                raise ClosureError(
                    "a vendored artifact must be a wheel file: " + str(path))
            check_wheel_platform(path.name, platform_tags=platform_tags,
                                 python_tag=python_tag)
            extra_requirements.extend(
                local_wheel_requirements(path, target=args.target))
        with tempfile.TemporaryDirectory(prefix="w02-vcs-") as scratch:
            workdir = Path(scratch)
            for source in args.vcs_requirement:
                for name, url, commit in vcs_pins(source):
                    wheel, reference = build_vcs_wheel(name, url, commit, workdir)
                    check_wheel_platform(wheel.name, platform_tags=platform_tags,
                                         python_tag=python_tag)
                    vendored.append(wheel)
                    provenance[_normalise(name)] = reference
                    extra_requirements.extend(
                        local_wheel_requirements(wheel, target=args.target))
            report = resolve_closure(args.requirements,
                                      python_version=python_tag,
                                      extra_requirements=extra_requirements)
            artifacts = download_artifacts(report, args.wheelhouse,
                                           platform_tags=platform_tags,
                                           python_tag=python_tag)
            artifacts.extend(add_local_wheels(
                vendored, args.wheelhouse, platform_tags=platform_tags,
                python_tag=python_tag, provenance=provenance))
        if not artifacts:
            raise ClosureError("resolved closure is empty")
        verify_closure_complete(artifacts, args.wheelhouse, target=args.target)
        requirements_hash = canonical_sha256(args.requirements)
        _write(args.lock, render_lock(artifacts, target=args.target,
                                      python_version=python_tag,
                                      requirements_sha256=requirements_hash))
        manifest = {
            "schema": SCHEMA,
            "target": args.target,
            "platform": list(platform_tags),
            "python_tag": python_tag,
            "release_version": args.version,
            "requirements": args.requirements.name,
            "requirements_sha256": requirements_hash,
            "artifacts": [
                {"name": item.name, "version": item.version,
                 "filename": item.filename, "sha256": item.sha256,
                 "url": item.url, "requires_python": item.requires_python,
                 "license": item.license}
                for item in artifacts],
        }
        _write(args.manifest, json.dumps(manifest, indent=2, sort_keys=True) + "\n")
        print(f"Closure built: {len(artifacts)} wheels -> {args.wheelhouse}")
        return 0

    if args.command == "hydrate":
        hydrate_reviewed_closure(
            args.requirements, args.lock, args.manifest, args.wheelhouse,
            target=args.target, vcs_sources=args.vcs_requirement)
        return 0

    if args.command == "verify":
        if args.target not in TARGETS:
            raise ClosureError("unsupported target: " + args.target)
        platform_tags, python_tag, _native, _environment = TARGETS[args.target]
        entries = parse_lock(args.lock.read_text(encoding="utf-8"))
        verify_wheelhouse(entries, args.wheelhouse, platform_tags=platform_tags,
                          python_tag=python_tag)
        if args.manifest:
            payload = json.loads(args.manifest.read_text(encoding="utf-8"))
            artifacts = [Artifact(
                name=str(item["name"]), version=str(item["version"]),
                filename=str(item["filename"]), sha256=str(item["sha256"]),
                url=str(item.get("url", "")), requires_python=str(item.get("requires_python", "")),
                license=str(item.get("license", ""))) for item in payload["artifacts"]]
            verify_manifest(artifacts, args.manifest)
            verify_closure_complete(artifacts, args.wheelhouse, target=args.target)
        print(f"Closure verified against {args.lock}")
        return 0

    if args.command == "install":
        args.target_dir.mkdir(parents=True, exist_ok=True)
        install_offline(args.wheelhouse, args.lock, args.target_dir)
        print("Offline installation succeeded with --no-index --require-hashes")
        return 0

    if args.command == "sbom":
        payload = json.loads(args.manifest.read_text(encoding="utf-8"))
        artifacts = [Artifact(
            name=str(item["name"]), version=str(item["version"]),
            filename=str(item["filename"]), sha256=str(item["sha256"]),
            url=str(item.get("url", "")), requires_python=str(item.get("requires_python", "")),
            license=str(item.get("license", ""))) for item in payload["artifacts"]]
        verify_manifest(artifacts, args.manifest)
        entries = parse_lock(args.lock.read_text(encoding="utf-8"))
        locked = {(name, version): digest for name, version, digest in entries}
        for artifact in artifacts:
            if locked.get((artifact.name, artifact.version)) != artifact.sha256:
                raise ClosureError("lock and manifest disagree: " + artifact.filename)
        document = render_sbom(artifacts, version=args.version, target=args.target,
                               python_version=str(payload.get("python_tag", "")))
        _write(args.sbom_out, json.dumps(document, indent=2, sort_keys=True) + "\n")
        buffer = io.StringIO()
        writer = csv.writer(buffer)
        writer.writerow(("distribution", "version", "declared_license", "approval"))
        writer.writerows(render_license_rows(artifacts))
        _write(args.licenses_out, buffer.getvalue())
        print(f"Runtime SBOM written for {len(artifacts)} locked distributions")
        return 0

    raise ClosureError("unknown command")


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except ClosureError as error:
        print("W02 closure error:", error, file=sys.stderr)
        raise SystemExit(2) from error
