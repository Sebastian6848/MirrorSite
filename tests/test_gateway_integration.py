"""Real Phase 2 services and clients. Runtime overrides are in gateway_fixture."""

from contextlib import ExitStack
import hashlib
import json
import re
import sys
import unittest
from urllib.parse import urljoin

from tests.gateway_fixture import Gateway, npm_publish_body, request


@unittest.skipUnless(sys.platform == "linux", "the real gateway requires Linux or WSL2")
class GatewayTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.gateway = Gateway(cls.enterClassContext(ExitStack()))

    def test_portal_routes_and_head(self):
        g = self.gateway
        status, headers, body = request(g.port, "/")
        self.assertEqual(status, 200)
        self.assertEqual(headers.get_content_type(), "text/html")
        self.assertEqual(body, (g.root / "web/index.html").read_bytes())
        for prefix in ("/pypi", "/npm"):
            status, headers, _ = request(g.port, prefix)
            self.assertEqual(status, 301)
            self.assertEqual(headers["Location"], prefix + "/")
        for path in ("/", "/pypi/simple/", "/npm/-/ping"):
            with self.subTest(path=path):
                self.assertEqual(request(g.port, path)[0], 200)
                status, _, body = request(g.port, path, "HEAD")
                self.assertEqual(status, 200)
                self.assertEqual(body, b"")

    def test_private_files_are_not_served_even_through_static_links(self):
        g = self.gateway
        sentinel = g.root / "private/test-sentinel"
        sentinel.write_text("private")
        (g.root / "web/test-link").symlink_to(sentinel)
        for path in ("/private/npm-import.json", "/npm/htpasswd", "/test-link"):
            with self.subTest(path=path):
                self.assertIn(request(g.port, path)[0], (403, 404))

    def test_pypi_normalization_and_wheel_link_preserve_origin_and_prefix(self):
        g = self.gateway
        index = g.origin + "/pypi/simple/mirror-demo/"
        status, headers, _ = request(g.port, "/pypi/simple/Mirror_Demo/")
        self.assertEqual(status, 301)
        self.assertEqual(headers["Location"], index)
        status, _, body = request(g.port, "/pypi/simple/mirror-demo/")
        self.assertEqual(status, 200)
        self.assertNotIn(b"127.0.0.1", body)
        link, = re.findall(r'href="([^"]+)"', body.decode())
        wheel = "mirror_demo-1.0.0-py3-none-any.whl"
        digest = hashlib.sha256((g.root / "python/packages" / wheel).read_bytes()).hexdigest()
        self.assertEqual(urljoin(index, link), f"{g.origin}/pypi/packages/{wheel}#sha256={digest}")

    def test_scoped_request_and_query_arrive_verbatim_and_tarball_is_canonical(self):
        g = self.gateway
        raw = "/@mirror%2fdemo?write=true&check=key%2Fvalue"
        status, _, body = request(g.port, "/npm" + raw, Host=f"other.test:{g.port}")
        self.assertEqual(status, 200)
        self.assertIn(raw, (g.root / "requests").read_text().splitlines())
        self.assertNotIn(b"127.0.0.1", body)
        package = json.loads(body)
        self.assertEqual(package["name"], "@mirror/demo")
        self.assertEqual(package["versions"]["1.0.0"]["dist"]["tarball"],
                         g.origin + "/npm/@mirror/demo/-/demo-1.0.0.tgz")

    def test_missing_packages_return_local_404_without_outbound_connections(self):
        g = self.gateway
        for path in ("/pypi/simple/mirror-absent/", "/npm/mirror-absent", "/npm/@mirror%2fmissing"):
            with self.subTest(path=path):
                status, headers, _ = request(g.port, path)
                self.assertEqual(status, 404)
                self.assertIsNone(headers["Location"])
        self.assertTrue((g.root / "pypi-observed").exists())
        self.assertIn("/mirror-absent", (g.root / "requests").read_text().splitlines())
        self.assertFalse((g.root / "outbound").exists(), "backend initiated an outgoing connection")

    def test_gateway_disallows_writes_and_strips_authentication(self):
        g = self.gateway
        for method in ("POST", "PUT", "DELETE", "PATCH"):
            for path in ("/", "/pypi/", "/npm/mirror-main"):
                with self.subTest(method=method, path=path):
                    self.assertEqual(request(g.port, path, method, **g.auth)[0], 405)
        status, _, direct = request(g.npm_port, "/-/whoami", **g.auth)
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(direct)["username"], "mirror-import")
        status, _, proxied = request(g.port, "/npm/-/whoami", **g.auth)
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(proxied), {})

    def test_loopback_denies_anonymous_upload_registration_and_publish(self):
        g = self.gateway
        status, headers, _ = request(g.pypi_port, "/pypi/", "POST", b"%3Aaction=file_upload",
                                     **{"Content-Type": "application/x-www-form-urlencoded"})
        self.assertEqual(status, 401)
        self.assertIn("Basic", headers["WWW-Authenticate"])
        registration = json.dumps({"name": "new-user", "password": "test-registration-only"}).encode()
        status, _, body = request(g.npm_port, "/-/user/org.couchdb.user:new-user", "PUT",
                                  registration, **{"Content-Type": "application/json"})
        self.assertEqual(status, 409)
        self.assertEqual(json.loads(body)["error"], "user registration disabled")
        for path, body in [
            ("/mirror-anon", npm_publish_body("mirror-anon", "module.exports = 1;")),
            ("/@mirror%2fanon", npm_publish_body("@mirror/anon", "module.exports = 2;")),
        ]:
            with self.subTest(path=path):
                status, _, _ = request(g.npm_port, path, "PUT", body, **{"Content-Type": "application/json"})
                self.assertEqual(status, 401)
                self.assertEqual(request(g.npm_port, path)[0], 404)

    def test_importer_can_publish_but_cannot_unpublish(self):
        g = self.gateway
        for path in ("/mirror-main", "/@mirror%2fdemo"):
            with self.subTest(path=path):
                status, _, body = request(g.npm_port, path)
                self.assertEqual(status, 200)
                package = json.loads(body)
                self.assertIn("1.0.0", package["versions"])
                delete = path + "/-rev/" + package["_rev"]
                self.assertEqual(request(g.npm_port, delete, "DELETE", **g.auth)[0], 403)
                self.assertEqual(request(g.npm_port, path)[0], 200)

    def test_pip_installs_and_imports_wheel_and_dependency_from_gateway(self):
        g = self.gateway
        start = g.access.stat().st_size
        target = g.work / "pip-client"
        g.run(g.python, "-m", "pip", "install", "--no-cache-dir", "--ignore-installed",
              "--only-binary=:all:", "--target", target, "--trusted-host", "localhost",
              "--index-url", g.origin + "/pypi/simple/", "mirror-demo==1.0.0")
        result = g.run(g.python, "-S", "-c", "import mirror_demo; print(mirror_demo.value)", cwd=target)
        self.assertEqual(result.strip(), "42")
        log = g.access.read_bytes()[start:].decode()
        for name in ("mirror_demo", "mirror_dep"):
            self.assertRegex(log, rf'GET /pypi/packages/{name}-1\.0\.0-py3-none-any\.whl HTTP/\S+" 200 ')

    def test_npm_installs_and_loads_scoped_and_transitive_packages_with_and_without_audit(self):
        g = self.gateway
        for audit in (True, False):
            with self.subTest(default_audit=audit):
                client = g.work / f"npm-client-{audit}"
                client.mkdir()
                (client / "package.json").write_text('{"name":"test-client","version":"1.0.0"}')
                start = g.access.stat().st_size
                g.run(g.node, g.npm, "install", "--cache", client / "cache", "--fetch-retries=0",
                      "--registry", g.origin + "/npm/", "--ignore-scripts", "--no-fund",
                      *([] if audit else ["--no-audit"]), "mirror-main@1.0.0", "@mirror/demo@1.0.0",
                      cwd=client)
                result = g.run(g.node, "-e", "console.log(require('mirror-main'), require('@mirror/demo'))",
                               cwd=client)
                self.assertEqual(result.strip(), "41 42")
                lock = json.loads((client / "package-lock.json").read_text())["packages"]
                log = g.access.read_bytes()[start:].decode()
                for name in ("mirror-leaf", "mirror-main", "@mirror/demo"):
                    path = f"/npm/{name}/-/{name.split('/')[-1]}-1.0.0.tgz"
                    self.assertEqual(lock["node_modules/" + name]["resolved"], g.origin + path)
                    self.assertRegex(log, rf'GET {re.escape(path)} HTTP/\S+" 200 ')
                if audit:
                    self.assertRegex(log, r'POST /npm/-/npm/v1/security/(advisories/bulk|audits/quick) HTTP/\S+" 405 ')
                else:
                    self.assertNotIn("POST ", log)
