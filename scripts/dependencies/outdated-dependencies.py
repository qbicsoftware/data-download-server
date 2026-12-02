#!/usr/bin/env python3
"""Report Maven dependencies that have a newer release available upstream.

Why this exists
---------------
Dependabot only rewrites version strings it can find in a pom.xml. For Maven it
cannot bump a transitive dependency at all: there is no lockfile, and a
transitive coordinate appears in no manifest this repository controls. The
resolved reactor has roughly 110 artifacts, most of them transitive, so
"Dependabot is green" says nothing about most of what ships.

This script closes that gap for *version freshness*. It reads the CycloneDX
aggregate SBOM (produced by `mvn makeAggregateBom`, one BOM over the whole
reactor, so every module and every resolved transitive artifact is present),
looks up the latest release of each Maven coordinate in Maven Central, and
writes a Markdown report plus a JSON summary. The workflow publishes the
Markdown as one tracking issue, updated in place, so a transitive bump does not
arrive as pull-request noise the way Dependabot's direct updates do.

Scope and deliberate limits
---------------------------
* Maven only. GitHub Actions are fully covered by Dependabot's single group.
* Nothing is upgraded here. The script reports; a human decides. An automatic
  transitive bump is exactly the change no build in this repository can review.
* The project's own `life.qbic*` coordinates are skipped: they are modules of
  this reactor (or artifacts hosted in the QBiC repository) and are not in
  Central.
* Pre-releases are never suggested for a stable coordinate. Reporting
  `spring-boot 4.3.0-M1` as the latest for `4.2.0` would be noise. Variant
  qualifiers (`-jre`, `-android`, `-jakarta`, ...) are never crossed: a `-jre`
  coordinate is not told to move to an `-android` build.
* Every finding names the action that actually moves the version: the local pin
  to bump, the declared dependency that owns it when that dependency is itself
  versioned here, or the imported BOM that decides it.

It fails loudly
---------------
An empty or unreadable SBOM, or a run where every Central lookup failed or
returned 404, exits 2 instead of writing "everything is current". A report that
renders an unreachable repository as a clean result is worse than no report.

BOM enrichment (following imported BOMs) is the one part that degrades instead
of failing: a Central hiccup on a BOM pom must not suppress a report whose
primary lookups all succeeded. The failure is listed in the report so the
"Behind an imported BOM" table is not silently wrong.

Usage
-----
  outdated-dependencies.py --sbom target/data-download-sbom.json
                           [--root .] [--markdown FILE] [--json FILE]
                           [--workers N] [--limit N] [--self-check]

Exit codes
----------
  0  report written
  2  the check could not be completed (SBOM missing/empty, no usable lookups)
"""

from __future__ import annotations

import argparse
import concurrent.futures
import glob
import json
import os
import re
import sys
import time
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
from collections import deque

CENTRAL = "https://repo.maven.apache.org/maven2"
USER_AGENT = "data-download-server-outdated-dependency-report"
OWN_GROUP_PREFIX = "life.qbic"
UPDATE_ORDER = {"major": 0, "minor": 1, "patch": 2, "unknown": 3}


class CheckError(RuntimeError):
    """The check could not be completed; never render this as 'up to date'."""


def log(msg: str) -> None:
    print(msg, file=sys.stderr)


# --------------------------------------------------------------------------
# version comparison
# --------------------------------------------------------------------------

# Maven's ComparableVersion orders qualifiers like this. Anything unknown sorts
# after a plain release, which matches Maven's behaviour for vendor suffixes
# such as "15.0.0.Final" (known) or "1.0-jre" (unknown, but still after 1.0).
QUALIFIER_ORDER = {
    "snapshot": -2,
    "alpha": -1,
    "a": -1,
    "beta": 0,
    "b": 0,
    "milestone": 1,
    "m": 1,
    "rc": 2,
    "cr": 2,
    "pre": 2,
    "preview": 2,
    "ea": 2,
    "": 3,
    "ga": 3,
    "final": 3,
    "release": 3,
    "sp": 4,
}

PRE_RELEASE_QUALIFIERS = {
    "snapshot", "alpha", "a", "beta", "b", "milestone", "m",
    "rc", "cr", "pre", "preview", "ea",
}

# Qualifiers that select a variant of the same artifact rather than an ordering.
# Guava publishes -jre and -android; other projects use -jakarta, -gwt or
# -no_aop. The numeric tuple cannot see the difference, so versions are only
# compared inside the same variant line.
FLAVOUR_QUALIFIERS = {
    "android", "gwt", "jakarta", "java8", "java11", "java17", "java21",
    "jre", "no_aop",
}

_NUMERIC_PREFIX = re.compile(r"^\s*v?(\d+(?:[._-]\d+)*)")
_QUALIFIER = re.compile(r"([A-Za-z]+)(\d*)")


def split_version(value: str):
    """Split a Maven version into (release_tuple, qualifier, qualifier_number).

    The release tuple is the leading numeric run ("15.0.0.Final" -> (15, 0, 0),
    "2.4-M5-groovy-4.0" -> (2, 4)). The first alphabetic run after it is the
    qualifier, with its trailing number if any ("-M5" -> ("m", 5)). Everything
    after that is vendor noise this report does not need to order.

    Returns None when the version has no leading number at all, and the caller
    then skips the coordinate instead of guessing - a wrong comparison would
    either invent an update or hide one.
    """
    text = (value or "").strip()
    if not text:
        return None
    match = _NUMERIC_PREFIX.match(text)
    if not match:
        return None
    release = tuple(int(part) for part in re.split(r"[._-]", match.group(1)))
    rest = text[match.end():]
    qualifier = _QUALIFIER.search(rest)
    if qualifier:
        name = qualifier.group(1).lower()
        number = int(qualifier.group(2)) if qualifier.group(2) else 0
    else:
        name, number = "", 0
    return release, name, number


def _qualifier_key(name: str, number: int):
    if name in QUALIFIER_ORDER:
        return QUALIFIER_ORDER[name], "", number
    return QUALIFIER_ORDER[""], name, number


def compare_versions(left: str, right: str):
    """Return -1, 0 or 1, or None when either side is unparseable."""
    a, b = split_version(left), split_version(right)
    if a is None or b is None:
        return None
    a_release, b_release = a[0], b[0]
    width = max(len(a_release), len(b_release))
    a_release = a_release + (0,) * (width - len(a_release))
    b_release = b_release + (0,) * (width - len(b_release))
    if a_release != b_release:
        return 1 if a_release > b_release else -1
    a_key, b_key = _qualifier_key(a[1], a[2]), _qualifier_key(b[1], b[2])
    if a_key == b_key:
        return 0
    return 1 if a_key > b_key else -1


def is_prerelease(value: str) -> bool:
    info = split_version(value)
    if info is None:
        return False
    return info[1] in PRE_RELEASE_QUALIFIERS or "snapshot" in (value or "").lower()


def flavour(value: str) -> str:
    """Return the variant qualifier of a version, or "" for the default line."""
    info = split_version(value)
    if info is None or info[1] not in FLAVOUR_QUALIFIERS:
        return ""
    return info[1]


def update_type(current: str, candidate: str) -> str:
    """Classify a bump as major/minor/patch using the numeric components only."""
    a, b = split_version(current), split_version(candidate)
    if a is None or b is None:
        return "unknown"
    width = max(len(a[0]), len(b[0]), 3)
    a_release = a[0] + (0,) * (width - len(a[0]))
    b_release = b[0] + (0,) * (width - len(b[0]))
    if a_release[0] != b_release[0]:
        return "major"
    if a_release[1] != b_release[1]:
        return "minor"
    if a_release[2] != b_release[2]:
        return "patch"
    # Same numbers, qualifier moved (1.0.0-RC1 -> 1.0.0, or -M4 -> -M5).
    return "patch"


def newest(versions, current: str):
    """Pick the newest version worth reporting, or None.

    Pre-releases are ignored for a stable coordinate, and SNAPSHOT builds are
    ignored always - neither is a release this service can adopt, and Central's
    <release> element happily points at a milestone. Versions from a different
    variant line (`-jre` vs `-android`) are ignored as well.
    """
    current_is_prerelease = is_prerelease(current)
    current_flavour = flavour(current)
    best = None
    for version in versions:
        if not version or "snapshot" in version.lower():
            continue
        if not current_is_prerelease and is_prerelease(version):
            continue
        if flavour(version) != current_flavour:
            continue
        if compare_versions(version, current) is None:
            continue
        if best is None or compare_versions(version, best) > 0:
            best = version
    return best


# --------------------------------------------------------------------------
# Maven Central lookups
# --------------------------------------------------------------------------

def metadata_url(group: str, artifact: str) -> str:
    return "{}/{}/{}/maven-metadata.xml".format(
        CENTRAL, group.replace(".", "/"), artifact
    )


def _fetch(url: str, attempts: int = 3):
    """Return the response body for a URL, None on 404, raise CheckError otherwise."""
    last_error = None
    for attempt in range(attempts):
        request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
        try:
            with urllib.request.urlopen(request, timeout=30) as response:
                return response.read()
        except urllib.error.HTTPError as exc:
            if exc.code == 404:
                return None
            last_error = exc
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            last_error = exc
        if attempt + 1 < attempts:
            time.sleep(1.5 * (attempt + 1))
    raise CheckError("cannot read {}: {}".format(url, last_error))


def fetch_versions(group: str, artifact: str):
    """Return the released versions of a coordinate, or None if Central has none.

    Raises CheckError when the repository is unreachable, so a network failure
    is never mistaken for "no newer version exists".
    """
    payload = _fetch(metadata_url(group, artifact))
    if payload is None:
        # Not in Central (QBiC-hosted artifacts). Not an error.
        return None
    try:
        root = ET.fromstring(payload)
    except ET.ParseError as exc:
        raise CheckError("cannot parse metadata for {}:{}: {}".format(
            group, artifact, exc))
    return [node.text.strip() for node in root.iter("version")
            if node.text and node.text.strip()]


# --------------------------------------------------------------------------
# SBOM + pom parsing
# --------------------------------------------------------------------------

def _localname(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def load_sbom(path):
    try:
        with open(path, encoding="utf-8") as handle:
            document = json.load(handle)
    except OSError as exc:
        raise CheckError("cannot read SBOM {}: {}".format(path, exc))
    except json.JSONDecodeError as exc:
        raise CheckError("SBOM {} is not valid JSON: {}".format(path, exc))

    components = document.get("components") or []
    if not components:
        raise CheckError("SBOM {} contains no components".format(path))
    return document


def component_coordinate(component):
    group = component.get("group") or ""
    name = component.get("name") or ""
    if not name:
        purl = component.get("purl") or ""
        match = re.match(r"pkg:maven/([^/]+)/([^@?]+)", purl)
        if not match:
            return None
        group, name = match.group(1), match.group(2)
    if not group:
        return None
    return group, name


def resolved_coordinates(sbom):
    """Map "group:artifact" -> highest resolved version, plus its bom-ref."""
    coordinates = {}
    for component in sbom.get("components") or []:
        coordinate = component_coordinate(component)
        version = component.get("version")
        if not coordinate or not version:
            continue
        group, name = coordinate
        if group.startswith(OWN_GROUP_PREFIX):
            continue
        if split_version(version) is None:
            log("skip unparseable version {}:{} {}".format(group, name, version))
            continue
        key = "{}:{}".format(group, name)
        previous = coordinates.get(key)
        if previous is None or (compare_versions(version, previous["version"]) or 0) > 0:
            coordinates[key] = {
                "group": group,
                "artifact": name,
                "version": version,
                "ref": component.get("bom-ref"),
            }
    return coordinates


def dependency_graph(sbom):
    graph = {}
    for entry in sbom.get("dependencies") or []:
        ref = entry.get("ref")
        if ref:
            graph[ref] = [dep for dep in (entry.get("dependsOn") or []) if dep]
    return graph


def owners(sbom, coordinates, declared):
    """Map each coordinate to the nearest declared dependency that pulls it in.

    Breadth-first from the aggregate root, so the answer is the shortest chain,
    which is the coordinate a human should bump. Coordinates that are declared
    themselves own themselves.

    A node can be reached first through a path with no declared ancestor (for
    example root -> module -> undeclared bridge -> artifact) and only later
    through a declared one. Re-visiting such a node once, when an owner becomes
    known, keeps its whole subtree attributed instead of silently dropping it.
    """
    graph = dependency_graph(sbom)
    root = ((sbom.get("metadata") or {}).get("component") or {}).get("bom-ref")
    by_ref = {item["ref"]: key for key, item in coordinates.items() if item["ref"]}

    owner_of = {}
    if not root or not graph:
        return owner_of

    seen = {root: None}
    queue = deque([(root, None)])
    while queue:
        ref, current_owner = queue.popleft()
        for child in graph.get(ref, []):
            child_key = by_ref.get(child)
            owner = child_key if (child_key and child_key in declared) else current_owner
            if child_key and owner:
                owner_of.setdefault(child_key, owner)
            if child not in seen:
                seen[child] = owner
                queue.append((child, owner))
            elif seen[child] is None and owner is not None:
                seen[child] = owner
                queue.append((child, owner))
    return owner_of


def pom_paths(root):
    paths = sorted(glob.glob(os.path.join(root or ".", "**", "pom.xml"), recursive=True))
    return [path for path in paths if "{}{}".format(os.sep, "target") + os.sep not in path]


def _text(element, name):
    for child in element:
        if _localname(child.tag) == name:
            return (child.text or "").strip()
    return None


def _resolve_properties(value, properties):
    if not value:
        return value
    for _ in range(5):
        replaced = re.sub(
            r"\$\{([^}]+)\}",
            lambda match: properties.get(match.group(1), match.group(0)),
            value,
        )
        if replaced == value:
            break
        value = replaced
    return value


def _pom_properties(project):
    properties = {}
    for element in project:
        if _localname(element.tag) != "properties":
            continue
        for prop in element:
            properties[_localname(prop.tag)] = (prop.text or "").strip()
    for name in ("groupId", "artifactId", "version"):
        value = _text(project, name)
        if value:
            properties.setdefault("project." + name, value)
    properties.setdefault("version", properties.get("project.version", ""))
    return properties


def _application_dependencies(project):
    """Yield the dependency elements that declare this project's dependencies.

    Only `project/dependencies` and `project/dependencyManagement/dependencies`
    count. Dependencies of build plugins and of profiles are build-time or
    conditional, and the SBOM describes the active build only; counting them
    would let a plugin coordinate shadow a runtime transitive with the same
    name.
    """
    for child in project:
        name = _localname(child.tag)
        if name == "dependencies":
            containers = [child]
        elif name == "dependencyManagement":
            containers = [entry for entry in child
                          if _localname(entry.tag) == "dependencies"]
        else:
            continue
        for container in containers:
            for dependency in container:
                if _localname(dependency.tag) == "dependency":
                    yield dependency


def declared_coordinates(root="."):
    """Return (declared, locally_versioned) coordinate sets.

    `declared` are the coordinates this repository writes down: direct
    dependencies and managed pins. Dependabot can rewrite those. BOM imports are
    not dependencies and are excluded.

    `locally_versioned` is the subset with an explicit <version> in a pom. Such
    a coordinate is decided by that pom even when an imported BOM happens to
    name the same version, so it must not be collapsed into the BOM table.
    """
    declared = set()
    locally_versioned = set()
    for path in pom_paths(root):
        try:
            project = ET.parse(path).getroot()
        except ET.ParseError as exc:
            raise CheckError("cannot parse {}: {}".format(path, exc))
        except OSError as exc:
            raise CheckError("cannot read {}: {}".format(path, exc))
        properties = _pom_properties(project)
        for element in _application_dependencies(project):
            if _text(element, "scope") == "import":
                continue
            group = _resolve_properties(_text(element, "groupId"), properties)
            artifact = _resolve_properties(_text(element, "artifactId"), properties)
            if not (group and artifact):
                continue
            key = "{}:{}".format(group, artifact)
            declared.add(key)
            if _text(element, "version"):
                locally_versioned.add(key)
    return declared, locally_versioned


def imported_boms(root="."):
    """Return {(group, artifact): version} for every BOM a pom imports.

    Insertion order is the import order, which is the precedence order Maven
    uses for imported BOMs: the first import wins for a duplicate coordinate.
    """
    boms = {}
    for path in pom_paths(root):
        try:
            project = ET.parse(path).getroot()
        except (ET.ParseError, OSError) as exc:
            raise CheckError("cannot read {}: {}".format(path, exc))
        properties = _pom_properties(project)
        for element in _application_dependencies(project):
            if _text(element, "scope") != "import":
                continue
            group = _resolve_properties(_text(element, "groupId"), properties)
            artifact = _resolve_properties(_text(element, "artifactId"), properties)
            version = _resolve_properties(_text(element, "version"), properties)
            if group and artifact and version and "${" not in version:
                boms[(group, artifact)] = version
    return boms


def _bom_url(group, artifact, version):
    return "{}/{}/{}/{}/{}-{}.pom".format(
        CENTRAL, group.replace(".", "/"), artifact, version, artifact, version
    )


def _read_bom(group, artifact, version, cache, failures):
    """Fetch and parse one BOM pom, or None with the failure recorded.

    Unlike the primary lookups this degrades instead of raising: a Central
    hiccup on one BOM must not suppress a report whose primary lookups all
    succeeded. The failure is carried into the report so the "Behind an
    imported BOM" table is visibly incomplete rather than silently wrong.
    """
    key = (group, artifact, version)
    if key in cache:
        return cache[key]
    project = None
    try:
        payload = _fetch(_bom_url(group, artifact, version))
    except CheckError as exc:
        log("::warning::cannot read BOM {}:{}:{}: {}".format(
            group, artifact, version, exc))
        failures.append("{}:{}:{}".format(group, artifact, version))
    else:
        if payload is None:
            log("BOM {}:{}:{} not found in Central; its versions stay hidden".format(
                group, artifact, version))
            failures.append("{}:{}:{}".format(group, artifact, version))
        else:
            try:
                project = ET.fromstring(payload)
            except ET.ParseError as exc:
                log("BOM {}:{}:{} is not parseable: {}".format(
                    group, artifact, version, exc))
                failures.append("{}:{}:{}".format(group, artifact, version))
    cache[key] = project
    return project


def _managed_dependencies(project):
    for element in project.iter():
        if _localname(element.tag) != "dependencyManagement":
            continue
        for container in element:
            if _localname(container.tag) != "dependencies":
                continue
            for dependency in container:
                if _localname(dependency.tag) == "dependency":
                    yield dependency


def bom_managed(boms):
    """Map "group:artifact" -> (top-level BOM, version) for versions a BOM pins.

    Imported BOMs import other BOMs (`spring-boot-dependencies` imports
    `spring-framework-bom`, `netty-bom`, ...), so imports are followed
    recursively. In Maven a BOM's own `<dependencyManagement>` entry wins over
    an entry it imports, and the first import wins over later ones; the
    expansion mirrors that with insertion order plus setdefault.

    Findings are attributed to the *top-level* BOM this project imports, because
    that is the coordinate a human can move (`spring.boot.version`), not the
    nested BOM they never wrote down.
    """
    managed = {}
    failures = []
    cache = {}
    seen = set()

    def expand(group, artifact, version, label):
        key = (group, artifact, version)
        if key in seen:
            return
        seen.add(key)
        project = _read_bom(group, artifact, version, cache, failures)
        if project is None:
            return
        properties = _pom_properties(project)
        imports = []
        # Own entries first: they take precedence over anything imported below.
        for dependency in _managed_dependencies(project):
            entry_group = _resolve_properties(_text(dependency, "groupId"), properties)
            entry_artifact = _resolve_properties(_text(dependency, "artifactId"), properties)
            entry_version = _resolve_properties(_text(dependency, "version"), properties)
            if _text(dependency, "scope") == "import":
                if entry_group and entry_artifact and entry_version \
                        and "${" not in entry_version:
                    imports.append((entry_group, entry_artifact, entry_version))
                continue
            if entry_group and entry_artifact and entry_version \
                    and "${" not in entry_version:
                managed.setdefault(
                    "{}:{}".format(entry_group, entry_artifact),
                    (label, entry_version),
                )
        for entry_group, entry_artifact, entry_version in imports:
            expand(entry_group, entry_artifact, entry_version, label)

    for (group, artifact), version in boms.items():
        expand(group, artifact, version, "{}:{}".format(group, artifact))
    return managed, failures


# --------------------------------------------------------------------------
# report
# --------------------------------------------------------------------------

def collect(sbom, root, workers, limit):
    coordinates = resolved_coordinates(sbom)
    if not coordinates:
        raise CheckError("SBOM contains no Maven components")
    declared, locally_versioned = declared_coordinates(root=root)
    owner_of = owners(sbom, coordinates, declared)
    inherited, bom_failures = bom_managed(imported_boms(root=root))

    keys = sorted(coordinates)
    if limit:
        keys = keys[:limit]

    def check(key):
        item = coordinates[key]
        return key, fetch_versions(item["group"], item["artifact"])

    results = {}
    failures = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=max(1, workers)) as pool:
        futures = {pool.submit(check, key): key for key in keys}
        for future in concurrent.futures.as_completed(futures):
            key = futures[future]
            try:
                resolved_key, versions = future.result()
            except CheckError as exc:
                failures.append(str(exc))
                continue
            results[resolved_key] = versions

    if not results:
        raise CheckError(
            "no Maven Central lookup succeeded ({} failed); the report would be "
            "empty for the wrong reason".format(len(failures))
        )
    if all(versions is None for versions in results.values()):
        # Every coordinate 404s: Central is unreachable behind a proxy, or the
        # metadata URL is wrong. Rendering this as "nothing is outdated" is the
        # exact failure mode the report exists to avoid.
        raise CheckError(
            "all {} Maven Central lookups returned 404; the repository is "
            "misconfigured or unreachable, not empty".format(len(results))
        )

    findings = []
    missing = []
    for key in keys:
        if key not in results:
            continue
        versions = results[key]
        item = coordinates[key]
        if versions is None:
            missing.append(key)
            continue
        latest = newest(versions, item["version"])
        if not latest or compare_versions(latest, item["version"]) <= 0:
            continue
        managed = inherited.get(key)
        # A BOM decides this version only if no local pom writes one down. The
        # local pin wins in Maven even when both name the same version, so
        # collapsing on version equality alone would hide the real action.
        bom = managed[0] if (managed and managed[1] == item["version"]
                             and key not in locally_versioned) else None
        owner = owner_of.get(key)
        findings.append({
            "coordinate": key,
            "group": item["group"],
            "artifact": item["artifact"],
            "current": item["version"],
            "latest": latest,
            "update": update_type(item["version"], latest),
            "direct": key in declared,
            "pinned": key in locally_versioned,
            "owner": owner,
            "owner_versioned": bool(owner and owner in locally_versioned),
            "bom": bom,
        })

    findings.sort(key=lambda f: (
        UPDATE_ORDER.get(f["update"], 9),
        f["direct"],
        f["coordinate"],
    ))
    owner_missing = any(
        not f["direct"] and not f["bom"] and not f["owner"] for f in findings)
    return {
        "checked": len(results),
        "not_in_central": missing,
        "failed": failures,
        "bom_failures": bom_failures,
        "owner_missing": owner_missing,
        "findings": findings,
    }


def _action(finding):
    if finding["bom"]:
        return "bump BOM `{}`".format(finding["bom"])
    if finding["pinned"]:
        return "bump `{}` itself".format(finding["coordinate"])
    if finding["owner"] and finding["owner_versioned"]:
        return "bump `{}`".format(finding["owner"])
    return "pin it in the root `<dependencyManagement>`"


def _pulled_in_by(finding):
    owner = finding["owner"]
    if not owner or owner == finding["coordinate"]:
        return "—"
    return "`{}`".format(owner)


def _table(findings):
    lines = [
        "| Dependency | Current | Latest | Update | Action | Pulled in by |",
        "| --- | --- | --- | --- | --- | --- |",
    ]
    for finding in findings:
        lines.append("| `{}:{}` | `{}` | `{}` | {} | {} | {} |".format(
            finding["group"],
            finding["artifact"],
            finding["current"],
            finding["latest"],
            finding["update"],
            _action(finding),
            _pulled_in_by(finding),
        ))
    return "\n".join(lines)


def _workflow_link():
    """Absolute link, because this Markdown is published as an issue body."""
    server = os.environ.get("GITHUB_SERVER_URL")
    repo = os.environ.get("GITHUB_REPOSITORY")
    path = ".github/workflows/outdated-dependency-report.yml"
    if server and repo:
        return "[Outdated Dependency Report]({}/{}/blob/main/{})".format(server, repo, path)
    return "[Outdated Dependency Report]({})".format(path)


def render_markdown(report, run_url=""):
    findings = report["findings"]
    inherited = [f for f in findings if f["bom"]]
    actionable = [f for f in findings if not f["bom"]]
    transitives = [f for f in actionable if not f["direct"]]
    directs = [f for f in actionable if f["direct"]]
    counts = {}
    for finding in findings:
        counts[finding["update"]] = counts.get(finding["update"], 0) + 1

    lines = [
        "# Outdated dependency report",
        "",
        "Updated automatically by the {} workflow. "
        "The body is replaced on every run; fix the workflow or the script, "
        "not this issue.".format(_workflow_link()),
    ]
    if run_url:
        lines.append("")
        lines.append("Last run: {}".format(run_url))
    lines += [
        "",
        "Dependabot rewrites only version strings written in a pom. A dependency "
        "reached transitively is written down in no manifest this repository "
        "controls, so nothing opens a pull request for it. **Action** names what "
        "actually moves the version: a local pin, a versioned dependency that "
        "owns it, or the imported BOM that decides it.",
        "",
        "| | Count |",
        "| --- | --- |",
        "| Total outdated | {} |".format(len(findings)),
        "| Major | {} |".format(counts.get("major", 0)),
        "| Minor | {} |".format(counts.get("minor", 0)),
        "| Patch | {} |".format(counts.get("patch", 0)),
        "| Actionable here | {} |".format(len(actionable)),
        "| Behind an imported BOM | {} |".format(len(inherited)),
        "| Coordinates checked | {} |".format(report["checked"]),
        "",
    ]

    if transitives:
        lines += [
            "## Transitive dependencies",
            "",
            "No Dependabot pull request exists or will exist for these. If "
            "**Action** says to pin one, add an entry to the root "
            "`<dependencyManagement>`; **Pulled in by** names the declared "
            "dependency that introduced it.",
            "",
            _table(transitives),
            "",
        ]

    if directs:
        lines += [
            "## Direct dependencies",
            "",
            "These are declared with a version in a pom (directly, or as a "
            "managed pin), so Dependabot can rewrite them: minor and patch land "
            "in the `minor-and-patch` group, each major gets its own pull "
            "request.",
            "",
            _table(directs),
            "",
        ]

    if inherited:
        per_bom = {}
        for finding in inherited:
            entry = per_bom.setdefault(finding["bom"], {})
            entry[finding["update"]] = entry.get(finding["update"], 0) + 1
            entry["total"] = entry.get("total", 0) + 1
        lines += [
            "## Behind an imported BOM",
            "",
            "These versions are decided by a BOM this project imports, not by "
            "the module poms. Bumping the individual artifacts would fight the "
            "BOM; bump the BOM (or the property that versions it) instead. "
            "Nested imports are followed, so an artifact decided by "
            "`spring-framework-bom` or `netty-bom` is attributed to the "
            "top-level BOM this project imports.",
            "",
            "| BOM | Artifacts | Major | Minor | Patch |",
            "| --- | --- | --- | --- | --- |",
        ]
        for bom, entry in sorted(per_bom.items()):
            lines.append("| `{}` | {} | {} | {} | {} |".format(
                bom,
                entry["total"],
                entry.get("major", 0),
                entry.get("minor", 0),
                entry.get("patch", 0),
            ))
        lines += ["", "<details><summary>Artifacts behind a BOM</summary>", "", _table(inherited), "", "</details>", ""]

    if not findings:
        lines += [
            "No checked dependency is behind upstream.",
            "",
        ]

    if report["not_in_central"]:
        lines += [
            "## Not in Maven Central",
            "",
            "Central returned no metadata for these. They are self-hosted, "
            "relocated, or not published there, so nothing can be compared.",
            "",
        ]
        lines += ["- `{}`".format(key) for key in report["not_in_central"]]
        lines.append("")

    if report.get("bom_failures"):
        lines += [
            "## BOM enrichment incomplete",
            "",
            "These imported BOMs could not be read from Central, so versions "
            "they decide may be missing from the table above:",
            "",
        ]
        lines += ["- `{}`".format(item) for item in report["bom_failures"]]
        lines.append("")

    if report.get("owner_missing"):
        lines += [
            "> Some transitive rows have no owner: the SBOM dependency graph did "
            "not link them to a declared dependency. Pin those explicitly.",
            "",
        ]

    if report["failed"]:
        lines += [
            "## Lookups that failed",
            "",
            "The report above is incomplete for these coordinates:",
            "",
        ]
        lines += ["- {}".format(item) for item in report["failed"]]
        lines.append("")

    return "\n".join(lines)


# --------------------------------------------------------------------------
# self-check
# --------------------------------------------------------------------------

def self_check():
    """The comparison decides what is reported, so assert it before trusting it."""
    cases = [
        # left, right, expected compare
        ("6.0.0", "6.0.1", -1),
        ("6.0.1", "6.0.0", 1),
        ("3.5.11", "4.0.0", -1),
        ("11.0.29", "11.0.30", -1),
        ("15.0.0.Final", "15.0.1", -1),
        ("1.4", "1.4.0", 0),
        ("2.4-M5-groovy-4.0", "2.4-M6-groovy-4.0", -1),
        ("1.0.0-RC1", "1.0.0", -1),
        ("1.0.0-SNAPSHOT", "1.0.0", -1),
        ("4.2.0", "4.3.0-M1", -1),
    ]
    failures = []
    for left, right, expected in cases:
        got = compare_versions(left, right)
        if got != expected:
            failures.append("{} vs {}: expected {}, got {}".format(left, right, expected, got))

    types = [
        ("3.5.11", "4.0.0", "major"),
        ("4.2.0", "4.3.0", "minor"),
        ("6.0.0", "6.0.1", "patch"),
        ("1.0.0-RC1", "1.0.0", "patch"),
    ]
    for current, candidate, expected in types:
        got = update_type(current, candidate)
        if got != expected:
            failures.append("update type {} -> {}: expected {}, got {}".format(
                current, candidate, expected, got))

    pre = [
        ("4.3.0-M1", True),
        ("1.0.0-SNAPSHOT", True),
        ("15.0.0.Final", False),
        ("6.0.1", False),
    ]
    for version, expected in pre:
        got = is_prerelease(version)
        if got != expected:
            failures.append("is_prerelease({}): expected {}, got {}".format(version, expected, got))

    # A coordinate on one variant line must never be moved to another.
    variants = [
        ("33.4.8-jre", "33.4.9-android", "33.4.8-jre"),
        ("33.4.8-jre", "33.4.9-jre", "33.4.9-jre"),
        ("33.4.8-android", "33.4.9-jre", "33.4.8-android"),
        ("15.0.0.Final", "15.0.1", "15.0.1"),
        ("1.0.0", "1.1.0-jre", "1.0.0"),
    ]
    for current, candidate, expected in variants:
        got = newest([current, candidate], current)
        if got != expected:
            failures.append("newest({}, {}): expected {}, got {}".format(
                current, candidate, expected, got))

    if failures:
        for failure in failures:
            log("::error::self-check failed: " + failure)
        raise CheckError("{} version-comparison self-check(s) failed".format(len(failures)))

    log("self-check: {} version cases, {} update types, {} pre-releases, "
        "{} variant cases pass".format(
            len(cases), len(types), len(pre), len(variants)))


# --------------------------------------------------------------------------
# main
# --------------------------------------------------------------------------

def write(path, text):
    directory = os.path.dirname(os.path.abspath(path))
    os.makedirs(directory, exist_ok=True)
    with open(path, "w", encoding="utf-8") as handle:
        handle.write(text)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--sbom", help="CycloneDX JSON SBOM")
    parser.add_argument("--root", default=".", help="directory to search for pom.xml")
    parser.add_argument("--markdown", help="write the Markdown report here")
    parser.add_argument("--json", dest="json_path", help="write the JSON summary here")
    parser.add_argument("--run-url", default="", help="link to the workflow run")
    parser.add_argument("--workers", type=int, default=6, help="parallel Central lookups")
    parser.add_argument("--limit", type=int, default=0, help="check at most N coordinates")
    parser.add_argument("--self-check", action="store_true",
                        help="assert version-comparison cases and exit")
    args = parser.parse_args(argv)

    try:
        self_check()
        if args.self_check:
            return 0
        if not args.sbom:
            raise CheckError("--sbom is required unless --self-check is used")

        sbom = load_sbom(args.sbom)
        report = collect(sbom, args.root, args.workers, args.limit)
        markdown = render_markdown(report, args.run_url)

        summary = {
            "checked": report["checked"],
            "outdated": len(report["findings"]),
            "actionable": sum(1 for f in report["findings"] if not f["bom"]),
            "transitive": sum(1 for f in report["findings"]
                              if not f["direct"] and not f["bom"]),
            "not_in_central": report["not_in_central"],
            "failed": report["failed"],
            "bom_failures": report["bom_failures"],
            "findings": report["findings"],
        }

        if args.markdown:
            write(args.markdown, markdown)
        else:
            print(markdown)
        if args.json_path:
            write(args.json_path, json.dumps(summary, indent=2) + "\n")

        log("checked {} coordinates: {} outdated ({} transitive), "
            "{} behind a BOM, {} not in Central, {} lookup(s) failed, "
            "{} BOM(s) unreadable".format(
                report["checked"],
                summary["outdated"],
                summary["transitive"],
                sum(1 for f in report["findings"] if f["bom"]),
                len(report["not_in_central"]),
                len(report["failed"]),
                len(report["bom_failures"]),
            ))
        if report["failed"]:
            log("::warning::{} coordinate(s) could not be checked: {}. "
                "The report is incomplete.".format(
                    len(report["failed"]), ", ".join(sorted(set(report["failed"]))[:5])))
        if report["bom_failures"]:
            log("::warning::{} BOM(s) could not be read; the BOM table is "
                "incomplete.".format(len(report["bom_failures"])))
        return 0
    except CheckError as exc:
        log("::error::{}".format(exc))
        return 2


if __name__ == "__main__":
    sys.exit(main())
