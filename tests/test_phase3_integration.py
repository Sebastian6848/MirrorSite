from contextlib import ExitStack
from base64 import b64encode
import hashlib
import json
import subprocess
from unittest import TestCase

from mirrorctl.batch import inspect_artifact, npm_filename
from tests.gateway_fixture import DIST, Gateway, PROJECT, make_wheel, request
from tests.test_batch import CREATED_AT, make_npm


class ManagedGateway(Gateway):
    def start_services(self, sockets, verdaccio):
        node = self.root / "runtime/node22/bin/node"
        node.parent.mkdir(parents=True)
        node.symlink_to(self.node)
        entry = self.root / "npm/app/node_modules/verdaccio/bin/verdaccio"
        entry.parent.mkdir(parents=True)
        entry.symlink_to(verdaccio)
        (self.root / "python/venv").symlink_to(self.python.parents[1])

        nginx_config = self.root / "config/nginx.conf"
        original = nginx_config.read_text()
        listen = f"listen {self.port};"
        if original.count(listen) != 1:
            raise AssertionError("Cannot constrain the test gateway to loopback")
        nginx_config.write_text(original.replace(listen, f"listen 127.0.0.1:{self.port};"))
        for reservation in sockets:
            reservation.close()
        self.stack.callback(self.cli, "stop", "--mode", "background")
        self.started = self.cli("start", "--mode", "background")

    def publish_packages(self):
        # Phase 3 tests drive writes through the normal CLI entry point.
        pass

    def cli(self, command, *args, expected=0, program=None):
        entry = ["-m", "mirrorctl"] if program is None else ["-c", program]
        result = subprocess.run([self.python, *entry, command, "--root", self.root, *args],
                                cwd=PROJECT, env=self.env, text=True, capture_output=True, timeout=120)
        if result.returncode != expected:
            raise AssertionError(f"{command} exited {result.returncode}\n{result.stdout}\n{result.stderr}")
        return json.loads(result.stdout)

    def make_batch(self, batch_id, wheels=(), npm=()):
        directory = self.work / batch_id
        directory.mkdir()
        files = []
        for module, source in wheels:
            parent = directory / "python"
            parent.mkdir(exist_ok=True)
            make_wheel(parent, module, source)
            files.append(inspect_artifact("python", parent / f"{module}-1.0.0-py3-none-any.whl"))
        for name, version in npm:
            parent = directory / "npm"
            if "/" in name:
                parent /= name.split("/")[0]
            parent.mkdir(parents=True, exist_ok=True)
            path = parent / npm_filename(name, version)
            make_npm(path, name=name, version=version)
            files.append(inspect_artifact("npm", path))
        entries = []
        for artifact in files:
            entry = {"kind": artifact.kind, "path": artifact.path.relative_to(directory).as_posix(),
                     "name": artifact.name, "version": artifact.version, "sha256": artifact.sha256}
            if artifact.integrity is not None:
                entry["integrity"] = artifact.integrity
            entries.append(entry)
        kinds = {artifact.kind for artifact in files}
        manifest = {"schema_version": 1, "batch_id": batch_id, "created_at": CREATED_AT,
                    "type": "mixed" if len(kinds) > 1 else kinds.pop(), "artifacts": entries}
        manifest_path = directory / "manifest.json"
        manifest_path.write_text(json.dumps(manifest))
        checksums = [(manifest_path.name, hashlib.sha256(manifest_path.read_bytes()).hexdigest())]
        checksums.extend((entry["path"], entry["sha256"]) for entry in entries)
        (directory / "SHA256SUMS").write_text("".join(f"{digest}  {path}\n" for path, digest in checksums))
        return directory


class Phase3IntegrationTests(TestCase):
    def install_clients(self, gateway, suffix):
        target = gateway.work / f"pip-{suffix}"
        gateway.run(gateway.python, "-m", "pip", "install", "--no-cache-dir", "--ignore-installed",
                    "--only-binary=:all:", "--target", target, "--trusted-host", "localhost",
                    "--index-url", gateway.origin + "/pypi/simple/", "requests==2.32.4", "rich==14.3.4")
        self.assertEqual("2.32.4", gateway.run(gateway.python, "-S", "-c",
                         "import requests, rich; print(requests.__version__)", cwd=target).strip())
        client = gateway.work / f"npm-{suffix}"
        client.mkdir()
        gateway.run(gateway.node, gateway.npm, "install", "--cache", client / "cache", "--fetch-retries=0",
                    "--registry", gateway.origin + "/npm/", "--ignore-scripts", "--no-fund", "--no-audit",
                    "lodash@4.17.21", "axios@0.27.2", "@phase3/demo@1.0.0", cwd=client)
        self.assertEqual("4.17.21 function 1", gateway.run(gateway.node, "-e",
                         "console.log(require('lodash').VERSION, typeof require('axios').get, "
                         "require('@phase3/demo'))", cwd=client).strip())

    def test_incremental_import_and_management_through_live_gateway(self):
        gateway = ManagedGateway(self.enterContext(ExitStack()))
        self.assertTrue(gateway.started["ok"])
        self.assertIn("systemd", gateway.started["warning"])
        status = gateway.cli("status")
        self.assertEqual({name: row["pid"] for name, row in gateway.started["services"].items()},
                         {name: row["pid"] for name, row in status["services"].items()})
        self.assertTrue(gateway.cli("health")["checks"]["gateway_read_only"]["ok"])

        mixed = gateway.make_batch("mixed", wheels=[("phase3_a", "item = 1\n"), ("phase3_b", "item = 2\n")],
                                   npm=[("@phase3/demo", "2.0.0-alpha.2"), ("@phase3/demo", "1.0.0"),
                                        ("@phase3/demo", "2.0.0-alpha.10"), ("@phase3/demo", "0.9.0"),
                                        ("@phase3/demo", "0.9.0+build.1")])
        self.assertEqual({"import": 7}, gateway.cli("import", mixed, "--dry-run")["counts"])
        self.assertEqual([], gateway.cli("history"))
        self.assertEqual(404, request(gateway.port, "/pypi/simple/phase3-a/")[0])
        self.assertEqual(404, request(gateway.port, "/npm/@phase3%2fdemo")[0])

        interruption = """
from unittest.mock import patch
from mirrorctl.__main__ import main
from mirrorctl.importer import verify_wheel
def interrupted(config, artifact):
    if artifact.name == "phase3-b":
        raise KeyboardInterrupt
    return verify_wheel(config, artifact)
with patch("mirrorctl.importer.verify_wheel", interrupted):
    raise SystemExit(main())
"""
        partial = gateway.cli("import", mixed, program=interruption, expected=130)
        self.assertEqual({"success": 1, "failed": 1, "skipped": 0, "not_attempted": 5}, partial["counts"])
        self.assertIn(str(gateway.root), partial["retry"])
        retried = gateway.cli("import", mixed)
        self.assertEqual({"skipped": 2, "success": 5, "failed": 0, "not_attempted": 0}, retried["counts"])
        self.assertEqual("already_completed", gateway.cli("import", mixed)["status"])
        history = gateway.cli("history", "mixed")
        self.assertEqual(["partial_failed", "completed"], [attempt["status"] for attempt in history["attempts"]])

        conflict = gateway.make_batch("conflict", wheels=[("must_stay_absent", "item = 0\n"),
                                                          ("phase3_a", "item = 99\n")])
        self.assertEqual("rejected", gateway.cli("import", conflict, expected=1)["status"])
        self.assertEqual(404, request(gateway.port, "/pypi/simple/must-stay-absent/")[0])
        npm_data = json.loads(request(gateway.port, "/npm/@phase3%2fdemo")[2])
        self.assertEqual("1.0.0", npm_data["dist-tags"]["latest"])
        self.assertIn("0.9.0+build.1", npm_data["versions"])
        older = gateway.make_batch("older", npm=[("@phase3/demo", "0.8.0")])
        self.assertEqual("completed", gateway.cli("import", older)["status"])
        self.assertEqual("1.0.0", json.loads(request(gateway.port, "/npm/@phase3%2fdemo")[2])["dist-tags"]["latest"])
        prereleases = gateway.make_batch("prereleases", npm=[("preview", "2.0.0-alpha.2"),
                                                             ("preview", "2.0.0-alpha.10")])
        self.assertEqual("completed", gateway.cli("import", prereleases)["status"])
        self.assertEqual("2.0.0-alpha.10", json.loads(request(gateway.port, "/npm/preview")[2])["dist-tags"]["latest"])

        converted = gateway.work / "converted"
        gateway.run(gateway.python, PROJECT / "scripts/convert_poc.py",
                    "--source", DIST / "mirror-test-packages-20260929.tar.gz", "--output-dir", converted)
        archive, = converted.glob("*.tar.gz")
        self.assertEqual(121, gateway.cli("import", archive, "--dry-run")["counts"]["import"])
        self.assertEqual(121, gateway.cli("import", archive)["counts"]["success"])
        self.assertEqual("already_completed", gateway.cli("import", archive)["status"])

        inventory = gateway.cli("inventory")["repositories"]
        self.assertEqual(33, inventory["python"]["counts"]["files"])
        self.assertEqual(100, inventory["npm"]["counts"]["files"])
        for kind, name in (("python", "requests"), ("npm", "@phase3/demo"), ("npm", "lodash")):
            project = next(row for row in inventory[kind]["projects"] if row["name"] == name)
            for file in project["versions"][0]["files"]:
                code, _, body = request(gateway.port, file["url"])
                self.assertEqual(200, code)
                self.assertEqual(file["sha256"], hashlib.sha256(body).hexdigest())
                if kind == "npm":
                    integrity = "sha512-" + b64encode(hashlib.sha512(body).digest()).decode("ascii")
                    self.assertEqual(file["integrity"], integrity)
        index = gateway.root / "web/inventory.json"
        gateway.cli("rebuild-index")
        code, _, data = request(gateway.port, "/inventory.json")
        self.assertEqual(200, code)
        self.assertEqual(inventory, json.loads(data)["repositories"])
        for forbidden in (str(gateway.root), "127.0.0.1", "private/", "htpasswd", "mirror-import"):
            self.assertNotIn(forbidden.encode(), data)

        index.write_text("corrupted")
        self.install_clients(gateway, "corrupt")
        index.unlink()
        self.install_clients(gateway, "missing")
        self.assertTrue(gateway.cli("restart", "--mode", "background")["ok"])
        self.assertTrue(gateway.cli("health")["ok"])
        self.assertTrue(gateway.cli("stop", "--mode", "background")["ok"])
        self.assertFalse(gateway.cli("health", expected=1)["ok"])
