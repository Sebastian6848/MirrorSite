import concurrent.futures
import json
import os
from pathlib import Path, PurePosixPath
import stat
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from mirrorctl import PROJECT_ROOT
from mirrorctl.config import validate_config


class DeploymentPathTests(unittest.TestCase):
    def test_target_paths_use_linux_semantics_on_any_host(self):
        config = validate_config({
            "site_name": "MirrorSite", "public_url": "http://mirror:8082",
        })
        self.assertEqual(config.root, PurePosixPath("/data/mirror-site"))
        self.assertEqual(config.nginx_binary, PurePosixPath("/data/nginx/sbin/nginx"))
        self.assertIs(type(config.root), PurePosixPath)


@unittest.skipUnless(sys.platform == "linux", "runtime initialization requires Linux")
class InstanceTests(unittest.TestCase):
    def setUp(self):
        temporary = self.enterContext(TemporaryDirectory())
        self.directory = Path(temporary).resolve()
        self.directory.chmod(0o711)
        self.root = self.directory / "mirror site"
        self.settings = {
            "site_name": "测试站", "public_url": "http://mirror:9082",
            "root": str(self.root),
        }
        self.config = validate_config(self.settings)
        self.credentials = self.root / "private/npm-import.json"
        self.htpasswd = self.root / "npm/htpasswd"

    def initialize(self):
        from mirrorctl.instance import initialize_instance

        initialize_instance(self.config)

    def test_cli_creates_the_expected_layout_with_worker_access_and_private_secrets(self):
        config_file = self.directory / "test.json"
        config_file.write_text(json.dumps(self.settings), encoding="utf-8")
        result = subprocess.run(
            [sys.executable, "-m", "mirrorctl", "init", "--config", str(config_file)],
            cwd=PROJECT_ROOT, capture_output=True, text=True, check=False,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn(str(self.root), result.stdout)
        for path in ("config", "deploy/systemd", "web", "python/packages", "npm/storage",
                     "npm/app", "runtime", "nginx/logs", "private",
                     *(f"nginx/temp/{name}" for name in ("client_body", "proxy", "fastcgi", "uwsgi", "scgi"))):
            with self.subTest(path=path):
                self.assertTrue((self.root / path).is_dir())
        for path in ("nginx", "nginx/temp", "nginx/logs", "web"):
            self.assertTrue((self.root / path).stat().st_mode & stat.S_IXOTH, path)
        self.assertTrue(self.root.stat().st_mode & stat.S_IXOTH)
        self.assertEqual(stat.S_IMODE((self.root / "private").stat().st_mode), 0o700)
        for path in (self.credentials, self.htpasswd):
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)

        credential = json.loads(self.credentials.read_text(encoding="utf-8"))
        self.assertEqual(credential["username"], "mirror-import")
        self.assertTrue(
            len(credential["password"]) == 43 and credential["password"].isascii(),
            "unexpected password format",
        )
        htpasswd = self.htpasswd.read_text(encoding="ascii")
        self.assertTrue(htpasswd.startswith("mirror-import:$apr1$"), "unexpected hash format")
        self.assertFalse(
            credential["password"] in htpasswd + result.stdout + result.stderr,
            "credential exposed in hash file or CLI output",
        )
        expected_text = {
            "config/mirror.json": "http://mirror:9082",
            "config/nginx.conf": "listen 9082;",
            "config/verdaccio.yaml": "max_body_size: 128mb",
            "deploy/systemd/mirror-site-nginx.service": "ExecStartPre=",
            "deploy/systemd/mirror-site-npm.service": "StandardOutput=journal",
            "deploy/systemd/mirror-site-pypi.service": "--disable-fallback",
            "web/index.html": "MirrorSite",
        }
        for path, expected in expected_text.items():
            with self.subTest(path=path):
                contents = (self.root / path).read_text(encoding="utf-8")
                self.assertIn(expected, contents)
                self.assertFalse(credential["password"] in contents, "credential exposed")
                self.assertNotIn("/data/mirror-poc", contents)
                self.assertNotIn("/etc/nginx", contents)

        verdaccio = (self.root / "config/verdaccio.yaml").read_text(encoding="utf-8")
        self.assertIn("middlewares:\n  audit:\n    enabled: false", verdaccio)
        self.assertIn("log:\n  type: stdout", verdaccio)

    def test_reinitialization_preserves_existing_files_and_restores_missing_outputs(self):
        self.initialize()
        old_credentials = self.credentials.read_bytes()
        old_htpasswd = self.htpasswd.read_bytes()
        keep = ("config/nginx.conf", "web/index.html", "python/packages/keep.whl",
                "npm/storage/packument.json")
        for name in keep:
            (self.root / name).write_bytes(b"locally maintained")
        npm_unit = self.root / "deploy/systemd/mirror-site-npm.service"
        npm_unit.unlink()

        self.initialize()

        self.assertTrue(npm_unit.is_file())
        self.assertEqual(self.credentials.read_bytes(), old_credentials)
        self.assertEqual(self.htpasswd.read_bytes(), old_htpasswd)
        for name in keep:
            self.assertEqual((self.root / name).read_bytes(), b"locally maintained")

    def test_regenerates_missing_hash_from_the_same_saved_credential(self):
        self.initialize()
        saved = self.credentials.read_bytes()
        self.htpasswd.unlink()
        self.initialize()
        self.assertEqual(self.credentials.read_bytes(), saved)
        self.assertEqual(stat.S_IMODE(self.htpasswd.stat().st_mode), 0o600)
        self.assertTrue(self.htpasswd.read_bytes().startswith(b"mirror-import:$apr1$"))

    def test_retries_after_interruption_between_link_and_staging_cleanup(self):
        self.initialize()
        staged = self.credentials.parent / ".mirrorctl-init-npm-import.json-interrupted"
        os.link(self.credentials, staged)
        saved = self.credentials.read_bytes()

        self.initialize()

        self.assertFalse(staged.exists())
        self.assertTrue(self.credentials.read_bytes() == saved, "credential changed")

    def test_rejects_an_unrelated_hardlink_to_the_private_credential(self):
        from mirrorctl.instance import InstanceError

        self.initialize()
        untracked = self.directory / "unexpected-link"
        os.link(self.credentials, untracked)
        with self.assertRaisesRegex(InstanceError, "single link"):
            self.initialize()
        self.assertTrue(untracked.exists())

    def test_never_replaces_hash_when_plaintext_is_missing(self):
        from mirrorctl.instance import InstanceError

        self.initialize()
        saved = self.htpasswd.read_bytes()
        self.credentials.unlink()
        with self.assertRaisesRegex(InstanceError, "htpasswd"):
            self.initialize()
        self.assertEqual(self.htpasswd.read_bytes(), saved)
        self.assertFalse(self.credentials.exists())

    def test_inconsistent_or_insecure_secret_files_are_rejected_without_disclosure(self):
        from mirrorctl.instance import InstanceError

        self.initialize()
        previous = json.loads(self.credentials.read_text(encoding="utf-8"))
        credentials = {**previous, "password": "A" * 43}
        self.credentials.write_text(json.dumps(credentials), encoding="utf-8")
        with self.assertRaisesRegex(InstanceError, "does not match") as result:
            self.initialize()
        for password in (previous["password"], credentials["password"]):
            self.assertFalse(password in str(result.exception), "credential exposed in error")
        self.credentials.chmod(0o644)
        with self.assertRaisesRegex(InstanceError, "0600"):
            self.initialize()
        self.assertEqual(stat.S_IMODE(self.credentials.stat().st_mode), 0o644)

    def test_rejects_symlinked_managed_paths_before_writing(self):
        from mirrorctl.instance import InstanceError

        outside = self.directory / "outside"
        outside.mkdir()
        self.root.symlink_to(outside, target_is_directory=True)
        with self.assertRaisesRegex(InstanceError, "symbolic link"):
            self.initialize()
        self.assertEqual(list(outside.iterdir()), [])
        self.root.unlink()

        self.root.mkdir()
        (self.root / "web").symlink_to(outside, target_is_directory=True)
        with self.assertRaisesRegex(InstanceError, "symbolic link"):
            self.initialize()
        self.assertEqual(list(outside.iterdir()), [])
        self.assertFalse((self.root / "config").exists())

    def test_rejects_runtime_directories_inside_the_source_or_poc(self):
        from mirrorctl.instance import InstanceError, initialize_instance

        source = self.directory / "checkout"
        (source / "web").mkdir(parents=True)
        (source / "web/index.html").write_text("portal", encoding="utf-8")
        for target in (source / "web/instance", self.directory / "Mirror-PoC/instance"):
            with self.subTest(target=target), patch("mirrorctl.instance.PROJECT_ROOT", source):
                config = validate_config({**self.settings, "root": str(target)})
                with self.assertRaisesRegex(InstanceError, "separate from the source and PoC"):
                    initialize_instance(config)
                self.assertFalse(target.exists())

    def test_rejects_reinitializing_with_different_settings(self):
        from mirrorctl.instance import InstanceError, initialize_instance

        self.initialize()
        changed = validate_config({
            **self.settings, "public_url": "http://other-mirror:9082",
        })
        snapshot = (self.root / "config/nginx.conf").read_bytes()
        with self.assertRaisesRegex(InstanceError, "config/mirror.json"):
            initialize_instance(changed)
        self.assertEqual((self.root / "config/nginx.conf").read_bytes(), snapshot)

    def test_concurrent_initializers_publish_a_single_credential_pair(self):
        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
            operations = [pool.submit(self.initialize) for _ in range(2)]
            for operation in operations:
                operation.result(timeout=20)
        password = json.loads(self.credentials.read_bytes())["password"]
        hashed = self.htpasswd.read_text(encoding="ascii").split(":", 1)[1].strip()
        salt = hashed.split("$")[2]
        reference = subprocess.check_output(
            ["openssl", "passwd", "-apr1", "-salt", salt, "-stdin"],
            input=password + "\n", text=True,
        ).strip()
        self.assertTrue(reference == hashed, "credential pair does not match")
        self.assertEqual(sorted(path.name for path in self.credentials.parent.iterdir()),
                         ["npm-import.json"])
