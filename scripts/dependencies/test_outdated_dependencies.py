#!/usr/bin/env python3
"""Tests for outdated-dependencies.py.

Run from the repository root:

    python3 -m unittest discover -s scripts/dependencies -p 'test_*.py' -v

The script decides "what to bump" from the SBOM graph and from imported BOMs,
so those two paths are tested with fixtures rather than left to the weekly run.
No network access is required.
"""

import importlib.util
import json
import tempfile
import textwrap
import unittest
from pathlib import Path
from unittest import mock

MODULE_PATH = Path(__file__).with_name("outdated-dependencies.py")
_SPEC = importlib.util.spec_from_file_location("outdated_dependencies", MODULE_PATH)
od = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(od)


def component(group, name, version, ref, scope=None):
    entry = {
        "group": group,
        "name": name,
        "version": version,
        "bom-ref": ref,
        "purl": "pkg:maven/{}/{}@{}".format(group, name, version),
    }
    if scope:
        entry["scope"] = scope
    return entry


def sbom(components, edges):
    """Build a minimal aggregate SBOM with `root` as the metadata component."""
    return {
        "bomFormat": "CycloneDX",
        "specVersion": "1.6",
        "metadata": {
            "component": {
                "bom-ref": "root",
                "group": "com.example",
                "name": "root",
                "version": "1.0",
            }
        },
        "components": components,
        "dependencies": [{"ref": ref, "dependsOn": children}
                         for ref, children in edges.items()],
    }


def bom_pom(entries=(), imports=()):
    """A BOM pom with direct managed entries and/or imported BOMs."""
    parts = []
    for group, artifact, version in entries:
        parts.append(
            "<dependency><groupId>{}</groupId><artifactId>{}</artifactId>"
            "<version>{}</version></dependency>".format(group, artifact, version))
    for group, artifact, version in imports:
        parts.append(
            "<dependency><groupId>{}</groupId><artifactId>{}</artifactId>"
            "<version>{}</version><type>pom</type><scope>import</scope>"
            "</dependency>".format(group, artifact, version))
    return (
        "<project><modelVersion>4.0.0</modelVersion>"
        "<groupId>com.example</groupId><artifactId>fixture</artifactId>"
        "<version>1</version><dependencyManagement><dependencies>"
        + "".join(parts)
        + "</dependencies></dependencyManagement></project>"
    ).encode()


def write_pom(directory, body):
    Path(directory, "pom.xml").write_text(textwrap.dedent(body), encoding="utf-8")


class VersionTest(unittest.TestCase):
    def test_comparison(self):
        self.assertEqual(od.compare_versions("6.0.0", "6.0.1"), -1)
        self.assertEqual(od.compare_versions("1.4", "1.4.0"), 0)
        self.assertEqual(od.compare_versions("1.9", "1.10"), -1)
        self.assertEqual(od.compare_versions("15.0.0.Final", "15.0.1"), -1)

    def test_update_type(self):
        self.assertEqual(od.update_type("3.5.11", "4.0.0"), "major")
        self.assertEqual(od.update_type("4.2.0", "4.3.0"), "minor")
        self.assertEqual(od.update_type("6.0.0", "6.0.1"), "patch")
        self.assertEqual(od.update_type("1.0.0-RC1", "1.0.0"), "patch")

    def test_variants_are_not_crossed(self):
        # Guava publishes -jre and -android; neither is an upgrade of the other.
        self.assertIsNone(od.newest(["33.4.9-android"], "33.4.8-jre"))
        self.assertEqual(od.newest(["33.4.9-jre"], "33.4.8-jre"), "33.4.9-jre")
        self.assertEqual(od.newest(["33.4.9-android"], "33.4.8-android"),
                         "33.4.9-android")
        # A stable artifact must not be moved to a variant build.
        self.assertIsNone(od.newest(["1.1.0-jre"], "1.0.0"))

    def test_prereleases_ignored_for_stable_coordinate(self):
        self.assertEqual(od.newest(["4.2.0", "4.3.0-M1"], "4.2.0"), "4.2.0")
        self.assertEqual(od.newest(["4.3.0-M1"], "4.2.0-M2"), "4.3.0-M1")


class OwnersTest(unittest.TestCase):
    def test_nearest_declared_wins_even_when_seen_first_without_owner(self):
        graph = sbom(
            [
                component("com.example", "bridge", "1.0", "bridge"),
                component("com.example", "owner", "1.0", "owner"),
                component("com.example", "transitive", "1.0", "transitive"),
                component("com.example", "deep", "1.0", "deep"),
            ],
            {
                "root": ["module"],
                # The bridge comes first: `transitive` is first reached without a
                # declared ancestor and must still end up owned by `owner`.
                "module": ["bridge", "owner"],
                "bridge": ["transitive"],
                "owner": ["transitive"],
                "transitive": ["deep"],
            },
        )
        coordinates = od.resolved_coordinates(graph)
        owner_of = od.owners(graph, coordinates, {"com.example:owner"})
        self.assertEqual(owner_of["com.example:owner"], "com.example:owner")
        self.assertEqual(owner_of["com.example:transitive"], "com.example:owner")
        self.assertEqual(owner_of["com.example:deep"], "com.example:owner")
        self.assertNotIn("com.example:bridge", owner_of)

    def test_missing_graph_returns_no_owners(self):
        graph = sbom([component("com.example", "x", "1.0", "x")], {})
        coordinates = od.resolved_coordinates(graph)
        self.assertEqual(od.owners(graph, coordinates, {"com.example:x"}), {})


class PomsTest(unittest.TestCase):
    def test_plugin_and_profile_dependencies_are_ignored(self):
        with tempfile.TemporaryDirectory() as root:
            write_pom(root, """
                <project>
                  <modelVersion>4.0.0</modelVersion>
                  <groupId>com.example</groupId>
                  <artifactId>root</artifactId>
                  <version>1</version>
                  <properties><lib.group>org.example</lib.group></properties>
                  <dependencies>
                    <dependency>
                      <groupId>${lib.group}</groupId>
                      <artifactId>lib</artifactId>
                      <version>1.0</version>
                    </dependency>
                    <dependency>
                      <groupId>com.example</groupId>
                      <artifactId>managed</artifactId>
                    </dependency>
                  </dependencies>
                  <dependencyManagement><dependencies>
                    <dependency>
                      <groupId>com.example</groupId>
                      <artifactId>pinned</artifactId>
                      <version>2.0</version>
                    </dependency>
                  </dependencies></dependencyManagement>
                  <profiles><profile><id>extra</id><dependencies>
                    <dependency>
                      <groupId>com.example</groupId>
                      <artifactId>profile-only</artifactId>
                      <version>1.0</version>
                    </dependency>
                  </dependencies></profile></profiles>
                  <build><plugins><plugin>
                    <groupId>com.example</groupId>
                    <artifactId>plugin</artifactId>
                    <version>1</version>
                    <dependencies><dependency>
                      <groupId>org.simplify4u</groupId>
                      <artifactId>pgp-keys-map</artifactId>
                      <version>1</version>
                    </dependency></dependencies>
                  </plugin></plugins></build>
                </project>
            """)
            declared, versioned = od.declared_coordinates(root=root)
        self.assertEqual(
            declared,
            {"org.example:lib", "com.example:managed", "com.example:pinned"},
        )
        self.assertEqual(
            versioned,
            {"org.example:lib", "com.example:pinned"},
        )


class BomTest(unittest.TestCase):
    def test_nested_imports_are_followed_and_attributed_to_top_level_bom(self):
        top = od._bom_url("com.example", "top", "1")
        nested = od._bom_url("com.example", "nested", "1")
        payloads = {
            top: bom_pom(
                entries=[("com.example", "own", "1")],
                imports=[("com.example", "nested", "1"),
                         # Self-import: must not recurse forever.
                         ("com.example", "top", "1")],
            ),
            nested: bom_pom(entries=[("com.example", "nested-lib", "2")]),
        }
        with mock.patch.object(od, "_fetch", side_effect=payloads.get):
            managed, failures = od.bom_managed(
                {("com.example", "top"): "1"})
        self.assertEqual(managed["com.example:own"], ("com.example:top", "1"))
        self.assertEqual(managed["com.example:nested-lib"], ("com.example:top", "2"))
        self.assertEqual(failures, [])

    def test_bom_fetch_failures_are_recorded_not_raised(self):
        missing = od._bom_url("com.example", "missing", "1")
        broken = od._bom_url("com.example", "broken", "1")

        def fetch(url):
            if url == missing:
                return None
            if url == broken:
                raise od.CheckError("central is down")
            return bom_pom()

        with mock.patch.object(od, "_fetch", side_effect=fetch):
            managed, failures = od.bom_managed(
                {("com.example", "missing"): "1", ("com.example", "broken"): "1"})
        self.assertEqual(managed, {})
        self.assertEqual(set(failures),
                         {"com.example:missing:1", "com.example:broken:1"})


class CollectTest(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.TemporaryDirectory()
        self.addCleanup(self.root.cleanup)
        write_pom(self.root.name, """
            <project>
              <modelVersion>4.0.0</modelVersion>
              <groupId>com.example</groupId>
              <artifactId>root</artifactId>
              <version>1</version>
              <properties><boot.version>4.2.0</boot.version></properties>
              <dependencies>
                <dependency>
                  <groupId>com.example</groupId>
                  <artifactId>managed</artifactId>
                </dependency>
              </dependencies>
              <dependencyManagement><dependencies>
                <dependency>
                  <groupId>com.example</groupId>
                  <artifactId>boot</artifactId>
                  <version>${boot.version}</version>
                  <type>pom</type>
                  <scope>import</scope>
                </dependency>
                <dependency>
                  <groupId>com.example</groupId>
                  <artifactId>pinned</artifactId>
                  <version>1.0</version>
                </dependency>
              </dependencies></dependencyManagement>
            </project>
        """)
        self.graph = sbom(
            [
                component("com.example", "pinned", "1.0", "pinned"),
                component("com.example", "managed", "1.0", "managed"),
                component("com.example", "nested-lib", "2.0", "nested-lib"),
                component("com.example", "unmanaged", "1.0", "unmanaged"),
            ],
            {
                "root": ["managed"],
                "managed": ["pinned", "nested-lib", "unmanaged"],
            },
        )
        boot = od._bom_url("com.example", "boot", "4.2.0")
        self.payloads = {
            boot: bom_pom(
                entries=[("com.example", "pinned", "1.0"),
                         ("com.example", "managed", "1.0")],
                imports=[("com.example", "framework", "1.0")],
            ),
            od._bom_url("com.example", "framework", "1.0"):
                bom_pom(entries=[("com.example", "nested-lib", "2.0")]),
        }
        self.versions = {
            "com.example:pinned": ["1.0", "2.0"],
            "com.example:managed": ["1.0", "1.1"],
            "com.example:nested-lib": ["2.0", "2.1"],
            "com.example:unmanaged": ["1.0", "1.1"],
        }

    def collect(self):
        with mock.patch.object(od, "_fetch", side_effect=self.payloads.get), \
                mock.patch.object(od, "fetch_versions",
                                  side_effect=lambda g, a: self.versions.get(
                                      "{}:{}".format(g, a))):
            return od.collect(self.graph, self.root.name, 1, 0)

    def finding(self, report, coordinate):
        return next(f for f in report["findings"] if f["coordinate"] == coordinate)

    def test_local_pin_is_actionable_and_not_collapsed(self):
        report = self.collect()
        pinned = self.finding(report, "com.example:pinned")
        self.assertIsNone(pinned["bom"])
        self.assertTrue(pinned["pinned"])
        self.assertEqual(od._action(pinned),
                         "bump `com.example:pinned` itself")

    def test_versionless_dependency_and_nested_import_collapse_to_top_bom(self):
        report = self.collect()
        managed = self.finding(report, "com.example:managed")
        self.assertEqual(managed["bom"], "com.example:boot")
        self.assertFalse(managed["pinned"])
        nested = self.finding(report, "com.example:nested-lib")
        self.assertEqual(nested["bom"], "com.example:boot")
        self.assertEqual(od._action(nested), "bump BOM `com.example:boot`")

    def test_transitive_without_versioned_owner_is_pinned(self):
        report = self.collect()
        unmanaged = self.finding(report, "com.example:unmanaged")
        self.assertEqual(unmanaged["owner"], "com.example:managed")
        self.assertFalse(unmanaged["owner_versioned"])
        self.assertEqual(od._action(unmanaged),
                         "pin it in the root `<dependencyManagement>`")

    def test_report_renders_action_and_owner_columns(self):
        markdown = od.render_markdown(self.collect())
        self.assertIn("| Dependency | Current | Latest | Update | Action | Pulled in by |",
                      markdown)
        self.assertIn("## Behind an imported BOM", markdown)
        self.assertIn("pin it in the root `<dependencyManagement>`", markdown)

    def test_every_404_is_an_error_not_an_empty_report(self):
        with mock.patch.object(od, "_fetch", side_effect=self.payloads.get), \
                mock.patch.object(od, "fetch_versions", return_value=None):
            with self.assertRaises(od.CheckError):
                od.collect(self.graph, self.root.name, 1, 0)


if __name__ == "__main__":
    unittest.main()
