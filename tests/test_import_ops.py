import hashlib
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import Mock, patch

from mirrorctl.config import validate_config


class ImportOperationsTests(TestCase):
    def setUp(self):
        workspace = self.enterContext(TemporaryDirectory())
        self.root = Path(workspace) / "site"
        self.root.mkdir()
        (self.root / "private").mkdir(mode=0o700)
        self.packages = self.root / "python/packages"
        self.packages.mkdir(parents=True)
        self.config = validate_config({
            "site_name": "Tests",
            "root": str(self.root),
            "public_url": "http://localhost:8082",
        })
        self.source = Path(workspace) / "batch"
        self.source.mkdir()
        artifacts = []
        for name in ("first", "second"):
            path = self.source / f"{name}-1.0-py3-none-any.whl"
            path.write_bytes(name.encode())
            artifacts.append(SimpleNamespace(kind="python", path=path, name=name,
                                             version="1.0", sha256=hashlib.sha256(name.encode()).hexdigest()))
        self.batch = SimpleNamespace(batch_id="sample", manifest_sha256="1" * 64,
                                     archive_sha256="2" * 64, artifacts=artifacts)

    def test_dry_run_and_conflict_leave_packages_and_history_untouched(self):
        from mirrorctl.importer import import_batch
        from mirrorctl.state import read_history

        report, code = import_batch(self.config, self.batch, dry_run=True)
        self.assertEqual(0, code)
        self.assertEqual(["first", "second"], [item["name"] for item in report["items"]])
        self.assertEqual({"import"}, {item["status"] for item in report["items"]})
        self.assertEqual([], read_history(self.root))
        self.assertEqual([], list(self.packages.iterdir()))
        conflict = self.packages / self.batch.artifacts[1].path.name
        conflict.write_bytes(b"different")
        report, code = import_batch(self.config, self.batch)
        self.assertEqual(1, code)
        self.assertEqual(["not_attempted", "conflict"], [item["status"] for item in report["items"]])
        self.assertEqual([conflict], list(self.packages.iterdir()))
        self.assertEqual([], read_history(self.root))

    def test_partial_retry_and_completed_replay(self):
        from mirrorctl.importer import import_batch
        from mirrorctl.repositories import RepositoryError
        from mirrorctl.state import read_history

        verifier = Mock(side_effect=[None, KeyboardInterrupt()])
        with patch("mirrorctl.importer.verify_wheel", verifier):
            report, code = import_batch(self.config, self.batch)
        self.assertEqual(130, code)
        self.assertEqual("partial_failed", report["status"])
        self.assertEqual(["success", "failed"], [item["status"] for item in report["items"]])
        self.assertEqual("partial_failed", read_history(self.root, "sample")["status"])
        self.assertEqual(2, len(list(self.packages.glob("*.whl"))))

        with patch("mirrorctl.importer.verify_wheel", side_effect=RepositoryError("HTTP failed")):
            self.assertEqual(1, import_batch(self.config, self.batch)[1])
        with patch("mirrorctl.importer.verify_wheel") as verifier:
            report, code = import_batch(self.config, self.batch)
            self.assertEqual(2, verifier.call_count)
        self.assertEqual(0, code)
        self.assertEqual(["skipped", "skipped"], [item["status"] for item in report["items"]])
        self.assertEqual(["partial_failed", "partial_failed", "completed"],
                         [attempt["status"] for attempt in read_history(self.root, "sample")["attempts"]])

        with patch("mirrorctl.importer.verify_wheel", side_effect=AssertionError("completed replay contacted HTTP")):
            self.assertEqual("already_completed", import_batch(self.config, self.batch)[0]["status"])
            self.batch.archive_sha256 = "3" * 64
            with self.assertRaisesRegex(ValueError, "different archive"):
                import_batch(self.config, self.batch)

    def test_equivalent_pep440_version_cannot_bypass_conflict_check(self):
        from mirrorctl.importer import import_batch

        (self.packages / "first-1.0.0-py3-none-any.whl").write_bytes(b"previous")
        report, code = import_batch(self.config, self.batch)
        self.assertEqual(1, code)
        self.assertEqual(["conflict", "not_attempted"], [item["status"] for item in report["items"]])
        self.assertEqual(1, len(list(self.packages.iterdir())))

    def test_retry_cleans_only_its_own_staged_wheel_link(self):
        from mirrorctl.importer import import_batch

        artifact = self.batch.artifacts[0]
        destination = self.packages / artifact.path.name
        destination.write_bytes(artifact.path.read_bytes())
        token = hashlib.sha256(os.fsencode(destination.name)).hexdigest()[:20]
        staged = self.packages / f".mirrorctl-{token}-interrupted"
        os.link(destination, staged)
        self.assertEqual(0, import_batch(self.config, self.batch, dry_run=True)[1])
        self.assertTrue(staged.exists())
        with patch("mirrorctl.importer.verify_wheel"):
            self.assertEqual(0, import_batch(self.config, self.batch)[1])
        self.assertFalse(staged.exists())
        self.assertEqual(1, destination.stat().st_nlink)

    def test_oversized_project_metadata_rejected_during_preflight(self):
        from mirrorctl.importer import import_batch

        (self.root / "npm/storage").mkdir(parents=True)
        path = self.source / "large-1.0.0.tgz"
        path.write_bytes(b"sample")
        self.batch.artifacts.append(SimpleNamespace(kind="npm", path=path, name="large",
                                                    version="1.0.0", sha256="f" * 64))
        with (patch("mirrorctl.importer.npm_packument", return_value=({}, None)),
              patch("mirrorctl.importer.npm_payload", return_value=b"x" * 100),
              patch("mirrorctl.importer.NPM_METADATA_BUDGET", 128)):
            report, code = import_batch(self.config, self.batch, dry_run=True)
        self.assertEqual(1, code)
        self.assertEqual("conflict", report["items"][-1]["status"])
        self.assertIn("project metadata", report["items"][-1]["error"])

    def test_abandoned_running_attempt_visible_in_history(self):
        from mirrorctl.state import read_history, write_history

        attempt = {"status": "running", "updated_at": "2026-12-17T00:00:00Z",
                   "counts": {"success": 1, "not_attempted": 1}}
        write_history(self.root, {"batch_id": "abandoned", "status": "running", "attempts": [attempt]})
        details = read_history(self.root, "abandoned")
        self.assertEqual("partial_failed", details["status"])
        self.assertTrue(details["attempts"][-1]["interrupted"])
        self.assertEqual("partial_failed", read_history(self.root)[0]["status"])

    def test_lock_is_exclusive(self):
        from mirrorctl.state import operation_lock

        with operation_lock(self.root):
            with self.assertRaisesRegex(ValueError, "another operation"):
                with operation_lock(self.root):
                    self.fail("entered busy lock")

    def test_checkpoint_failure_reports_verified_artifacts_and_leaves_retry(self):
        from mirrorctl.importer import import_batch
        from mirrorctl.state import read_history, write_history

        calls = 0

        def checkpoint(root, record):
            nonlocal calls
            calls += 1
            if calls == 2:
                raise KeyboardInterrupt
            write_history(root, record)

        with (patch("mirrorctl.importer.verify_wheel"),
              patch("mirrorctl.importer.write_history", side_effect=checkpoint)):
            report, code = import_batch(self.config, self.batch)
        self.assertEqual(130, code)
        self.assertEqual(["success", "not_attempted"], [item["status"] for item in report["items"]])
        self.assertEqual("partial_failed", read_history(self.root, "sample")["status"])

    def test_authentication_is_never_sent_to_an_unverified_listener(self):
        from mirrorctl.repositories import local_response
        from mirrorctl.services import ServiceError

        with patch("mirrorctl.repositories.HTTPConnection") as connection:
            with self.assertRaisesRegex(ServiceError, "wrong listener"):
                with local_response(14873, "/package", method="PUT", headers={"Authorization": "Basic test"},
                                    verify_peer=Mock(side_effect=ServiceError("wrong listener"))):
                    self.fail("unverified peer returned a response")
            connection.return_value.connect.assert_called_once()
            connection.return_value.request.assert_not_called()
            connection.return_value.close.assert_called_once()

    def test_inventory_and_index_use_repository_files(self):
        from tests.gateway_fixture import make_wheel
        from mirrorctl.inventory import inventory, rebuild_index

        (self.root / "web").mkdir()
        (self.root / "npm/storage").mkdir(parents=True)
        make_wheel(self.packages, "mirror_demo", "value = 42\n")
        index = self.root / "web/inventory.json"
        index.write_text("damaged")
        self.assertEqual({"projects": 1, "versions": 1, "files": 1},
                         inventory(self.config)["repositories"]["python"]["counts"])
        rebuild_index(self.config)
        text = index.read_text()
        self.assertIn("/pypi/packages/mirror_demo-1.0.0-py3-none-any.whl", text)
        self.assertNotIn(str(self.root), text)
        self.assertNotIn("127.0.0.1", text)
