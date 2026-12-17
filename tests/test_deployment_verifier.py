import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
from unittest import TestCase

from tests.gateway_fixture import PROJECT


class DeploymentVerifierTests(TestCase):
    def setUp(self):
        self.work = Path(self.enterContext(TemporaryDirectory()))
        self.root = self.work / "site"
        self.origin = "http://localhost:8082"
        for directory in ("app", "bin", "config", "python/venv/bin"):
            (self.root / directory).mkdir(parents=True, exist_ok=True)
        (self.root / "app/mirrorctl").symlink_to(PROJECT / "mirrorctl")
        (self.root / "python/venv/bin/python").symlink_to(sys.executable)
        (self.root / "config/mirror.json").write_text(json.dumps({
            "root": str(self.root), "public_url": self.origin, "site_name": "Smoke",
        }))
        self.executable(self.root / "bin/mirrorctl", "#!/bin/sh\nexit 0\n")
        self.pip = self.work / "unused-pip"
        self.executable(self.pip, "#!/bin/sh\necho 'unexpected pip invocation' >&2\nexit 79\n")
        self.executable(self.work / "curl", f"""#!{sys.executable}
import json, os, sys
from pathlib import Path
from urllib.parse import urlsplit
args = sys.argv[1:]
path = urlsplit(args[-1]).path
status = 200
if "-X" in args:
    status = 405
elif path == "/inventory.json" or "mirror-site-absent" in path:
    status = 404
destination = Path(args[args.index("-o") + 1])
if destination != Path("/dev/null") and path == "/site.json":
    destination.write_text(os.environ["SITE_JSON"])
print(status, end="")
""")
        self.metadata = {"site_name": "Smoke", "public_url": self.origin,
                         "pypi_prefix": "/pypi", "npm_prefix": "/npm"}

    def executable(self, path, script):
        path.write_text(script)
        path.chmod(0o700)

    def verify(self, *args):
        env = {**os.environ, "SITE_JSON": json.dumps(self.metadata),
               "PATH": str(self.work) + os.pathsep + os.environ["PATH"]}
        return subprocess.run(["bash", PROJECT / "scripts/verify_deployment.sh", "--root", self.root, *args],
                              env=env, cwd=self.work, capture_output=True, text=True, timeout=10)

    def test_full_smoke_requires_the_index_after_import(self):
        self.assertEqual(0, self.verify().returncode)
        result = self.verify("--smoke-client", "--pip-python", self.pip)
        self.assertNotEqual(0, result.returncode)
        self.assertIn("/inventory.json", result.stderr)
        self.assertNotIn("unexpected pip invocation", result.stderr)

    def test_rejects_extra_fields_in_public_site_metadata(self):
        self.metadata["private_path"] = str(self.root / "private")
        result = self.verify()
        self.assertNotEqual(0, result.returncode)
        self.assertIn("site.json", result.stderr)
