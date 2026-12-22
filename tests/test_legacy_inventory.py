import contextlib
import io
import json
import tempfile
import unittest
from pathlib import Path

from workshop_api.legacy_inventory import InvalidFixture, inventory, main


def model(version=2, **changes):
    return {"id": "arm", "version": version, "source": "urdf", "digest": "a" * 64,
            "sourceFile": "source.zip", "sourceDigest": "b" * 64, "dimensions": [1, 1, 1],
            **changes}


def fixture(*assets, **body):
    return {"projects": [{"id": "2027/private-team/private-member",
                          "body": {"assets": list(assets), **body}}]}


class InventoryTest(unittest.TestCase):
    def test_pinned_history_and_changed_urdf(self):
        assembly = {"id": "scene", "version": 1, "source": "assembly", "manifest": {
            "schemaVersion": 1,
            "instances": [{"assetId": "arm", "assetVersion": v} for v in (1, 8)],
        }}
        report = inventory(fixture(model(deleted=True), assembly,
                                   history={"arm": {"1": model(1, sourceDigest="c" * 64)}}))
        self.assertEqual(report["counts"]["divergent_historical_geometry"], 1)
        self.assertEqual(report["counts"]["references_to_historical_versions"], 1)
        self.assertEqual(report["counts"]["unresolved_pinned_references"], 1)
        self.assertEqual(report["counts"]["soft_deleted_assets"], 1)
        self.assertFalse(report["cutover_approved"])
        self.assertNotIn("private-team", json.dumps(report))

    def test_legacy_snapshots_nodes_jobs(self):
        assembly = {"id": "scene", "version": 1, "source": "assembly",
                    "snapshot": [{"asset": "arm", "version": 2}]}
        report = inventory(fixture(model(), assembly, nodes=[{"asset": "arm"}],
                                   undo=[[{"asset": "missing"}]], jobs={"j": {"status": "pending"}}))
        self.assertEqual(report["counts"]["pinned_references"], 1)
        self.assertEqual(report["counts"]["legacy_scene_references"], 2)
        self.assertEqual(report["counts"]["unresolved_legacy_scene_references"], 1)
        self.assertEqual(report["counts"]["legacy_active_jobs"], 1)

    def test_unknown_and_modified_geometry(self):
        for historical, counter in [
            (model(1, digest=""), "unverified_historical_geometry"),
            (model(1, dimensions=[2, 1, 1]), "divergent_historical_geometry"),
        ]:
            with self.subTest(counter=counter):
                result = inventory(fixture(model(), history={"arm": {"1": historical}}))
                self.assertEqual(result["counts"][counter], 1)

    def test_orphan_and_same_version_history(self):
        report = inventory(fixture(model(), history={
            "arm": {"2": model(2)}, "missing": {"1": model(1, id="missing")},
        }))
        self.assertEqual(report["counts"]["inconsistent_history"], 1)
        self.assertEqual(report["counts"]["orphan_history"], 1)

    def test_no_cross_project_resolution(self):
        a = fixture(model())
        b = fixture(nodes=[{"asset": "arm"}])
        b["projects"][0]["id"] = "another"
        a["projects"].extend(b["projects"])
        self.assertEqual(inventory(a)["counts"]["unresolved_legacy_scene_references"], 1)

    def test_reject_bad_version_and_duplicates(self):
        for value in (fixture(model(True)), fixture(model(), model())):
            with self.subTest(value=value), self.assertRaises(InvalidFixture):
                inventory(value)

    def test_cli_failure_is_redacted_and_no_write(self):
        raw = '{"projects":[],"projects":[{"id":"secret"}]}'
        with tempfile.TemporaryDirectory() as td:
            path = Path(td, "secret-path.json")
            path.write_text(raw, encoding="utf-8")
            with contextlib.redirect_stdout(io.StringIO()) as output:
                self.assertEqual(main(["--fixture", str(path)]), 2)
            self.assertNotIn("secret", output.getvalue())
            self.assertEqual(path.read_text(encoding="utf-8"), raw)

    def test_cli_success(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td, "synthetic.json")
            path.write_text(json.dumps(fixture(model())), encoding="utf-8")
            with contextlib.redirect_stdout(io.StringIO()) as output:
                self.assertEqual(main(["--fixture", str(path)]), 0)
            self.assertEqual(json.loads(output.getvalue())["counts"]["assets"], 1)
