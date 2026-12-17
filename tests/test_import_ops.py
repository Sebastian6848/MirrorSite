import hashlib
import json
import os
from pathlib import Path
import shlex
import shutil
import socket
import subprocess
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import Mock, patch

from mirrorctl import PROJECT_ROOT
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

    def test_completed_directory_import_binds_first_non_dry_archive(self):
        from mirrorctl.importer import import_batch
        from mirrorctl.state import read_history

        self.batch.archive_sha256 = None
        with patch("mirrorctl.importer.verify_wheel"):
            self.assertEqual("completed", import_batch(self.config, self.batch)[0]["status"])
        history_path = self.root / "private/imports/sample.json"
        original = history_path.stat()
        self.batch.archive_sha256 = "2" * 64
        with patch("mirrorctl.importer.verify_wheel", side_effect=AssertionError("replay contacted HTTP")):
            self.assertEqual("already_completed", import_batch(self.config, self.batch, dry_run=True)[0]["status"])
            self.assertIsNone(read_history(self.root, "sample")["archive_sha256"])
            self.assertEqual(original.st_ino, history_path.stat().st_ino)
            self.assertEqual(original.st_mtime_ns, history_path.stat().st_mtime_ns)
            self.assertEqual("already_completed", import_batch(self.config, self.batch)[0]["status"])
            record = read_history(self.root, "sample")
            self.assertEqual("2" * 64, record["archive_sha256"])
            self.assertEqual(["completed"], [attempt["status"] for attempt in record["attempts"]])
            self.batch.archive_sha256 = "3" * 64
            with self.assertRaisesRegex(ValueError, "different archive"):
                import_batch(self.config, self.batch)

    def test_emitted_retry_runs_from_arbitrary_cwd(self):
        from tests.gateway_fixture import make_wheel

        root = self.root.with_name("installed-site")
        config = root / "config/mirror.json"
        config.parent.mkdir(parents=True)
        (root / "private").mkdir(mode=0o700)
        (root / "python/packages").mkdir(parents=True)
        # Reserve a closed port so the first import predictably reports a retry.
        pypi = self.enterContext(socket.socket())
        pypi.bind(("127.0.0.1", 0))
        config.write_text(json.dumps({"site_name": "Tests", "root": str(root),
                                      "public_url": "http://localhost:8082",
                                      "pypi_port": pypi.getsockname()[1]}))
        directory = root.parent / "increment 'test'"
        wheels = directory / "python"
        wheels.mkdir(parents=True)
        make_wheel(wheels, "retry_test", "answer = 42\n")
        wheel, = wheels.iterdir()
        artifact = {"kind": "python", "name": "retry-test", "version": "1.0.0",
                    "path": wheel.relative_to(directory).as_posix(),
                    "sha256": hashlib.sha256(wheel.read_bytes()).hexdigest()}
        manifest = json.dumps({"schema_version": 1, "batch_id": "retry", "type": "python",
                               "created_at": "2026-12-17T00:00:00Z", "artifacts": [artifact]}).encode()
        (directory / "manifest.json").write_bytes(manifest)
        (directory / "SHA256SUMS").write_text(f"{hashlib.sha256(manifest).hexdigest()}  manifest.json\n"
                                             f"{artifact['sha256']}  {artifact['path']}\n")

        shutil.copytree(PROJECT_ROOT / "mirrorctl", root / "app/mirrorctl",
                        ignore=shutil.ignore_patterns("__pycache__"))
        wrapper = root / "bin/mirrorctl"
        wrapper.parent.mkdir()
        wrapper.write_text("#!/bin/sh\n"
                           f"export PYTHONPATH={shlex.quote(str(root / 'app'))}${{PYTHONPATH:+:\"$PYTHONPATH\"}}\n"
                           f"exec {shlex.quote(sys.executable)} -P -m mirrorctl \"$@\"\n")
        wrapper.chmod(0o755)
        (root.parent / "mirrorctl.py").write_text("raise AssertionError('imported from the working directory')\n")

        env = dict(os.environ)
        env["PYTHONPATH"] = os.pathsep.join(str(Path(entry).resolve())
                                            for entry in env.get("PYTHONPATH", "").split(os.pathsep)
                                            if entry and Path(entry).resolve() != PROJECT_ROOT)
        for entry, cwd in (([wrapper], root.parent), ([sys.executable, "-m", "mirrorctl"], PROJECT_ROOT)):
            with self.subTest(entry=entry):
                result = subprocess.run([*entry, "import", "--root", root, os.path.relpath(directory, cwd)], cwd=cwd,
                                        env=env, capture_output=True, text=True, timeout=10)
                self.assertEqual(1, result.returncode, result.stderr)
                self.assertTrue(result.stdout, result.stderr)
                retry = json.loads(result.stdout)["retry"]
                retried = subprocess.run(["sh", "-c", retry], cwd=root.parent, env=env,
                                         capture_output=True, text=True, timeout=10)
                self.assertEqual(1, retried.returncode, retried.stderr)
                self.assertTrue(retried.stdout, retried.stderr)
                self.assertEqual("partial_failed", json.loads(retried.stdout)["status"])
                if entry == [wrapper]:
                    self.assertEqual(str(wrapper), shlex.split(retry)[0])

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

    def test_npm_preflight_rejects_version_components_beyond_javascript_safe_integer(self):
        from mirrorctl.batch import inspect_artifact, npm_filename
        from mirrorctl.importer import import_batch
        from mirrorctl.semver import semver_key
        from mirrorctl.state import read_history
        from tests.test_batch import make_npm

        (self.root / "npm/storage").mkdir(parents=True)
        supported = ("9007199254740991.0.0", "1.9007199254740991.0", "1.0.9007199254740991",
                     "1.0.0-9007199254740992")
        unsupported = ("9007199254740992.0.0", "1.9007199254740992.0", "1.0.9007199254740992")
        with (patch("mirrorctl.importer.npm_packument", return_value=({}, None)),
              patch("mirrorctl.importer.npm_credentials", return_value={}),
              patch("mirrorctl.services.verify_npm_listener")):
            for version in (*supported, *unsupported):
                with self.subTest(version=version):
                    path = self.source / npm_filename("numeric", version)
                    make_npm(path, name="numeric", version=version)
                    self.batch.artifacts = [inspect_artifact("npm", path)]
                    report, code = import_batch(self.config, self.batch, dry_run=True)
                    if version in supported:
                        self.assertEqual((0, "dry_run"), (code, report["status"]))
                    else:
                        self.assertEqual((1, "rejected"), (code, report["status"]))
                        self.assertIn("Verdaccio", report["items"][0]["error"])
                        self.assertEqual(1, import_batch(self.config, self.batch)[1])
        self.assertGreater(semver_key(unsupported[0]), semver_key(supported[0]))
        self.assertGreater(semver_key("1.0.0-9007199254740993"), semver_key(supported[-1]))
        self.assertEqual([], read_history(self.root))
        self.assertEqual([], list((self.root / "npm/storage").iterdir()))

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
