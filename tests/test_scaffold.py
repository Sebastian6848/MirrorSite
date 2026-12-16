import json
from pathlib import Path, PurePosixPath
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest


PROJECT_ROOT = Path(__file__).resolve().parents[1]


class CliTests(unittest.TestCase):
    def test_help_lists_version(self):
        result = subprocess.run(
            [sys.executable, "-m", "mirrorctl", "--help"],
            cwd=PROJECT_ROOT, capture_output=True, text=True,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("version", result.stdout)

    def test_version_reads_project_version(self):
        result = subprocess.run(
            [sys.executable, "-m", "mirrorctl", "version"],
            cwd=PROJECT_ROOT, capture_output=True, text=True,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, "1.0.0\n")


class ConfigTests(unittest.TestCase):
    def test_sample_config_loads_with_the_deployment_baseline(self):
        from mirrorctl.config import load_config

        config = load_config(PROJECT_ROOT / "config/mirror.json")
        self.assertEqual(config.public_url, "http://10.113.108.211:8082")
        self.assertEqual(config.listen_port, 8082)
        self.assertEqual(config.root, PurePosixPath("/data/mirror-site"))
        self.assertEqual(config.nginx_binary, PurePosixPath("/data/nginx/sbin/nginx"))
        self.assertEqual(config.upstream_host, "127.0.0.1")
        self.assertEqual((config.pypi_port, config.pypi_prefix), (18080, "/pypi"))
        self.assertEqual((config.npm_port, config.npm_prefix), (14873, "/npm"))

    def test_missing_required_fields_and_invalid_json_are_reported(self):
        from mirrorctl.config import ConfigError, load_config

        with TemporaryDirectory() as directory:
            path = Path(directory) / "mirror.json"
            for content, field in [
                ('{"site_name": "MirrorSite"}', "public_url"),
                ('{"public_url": "http://mirror:8082"}', "site_name"),
                ('{"site_name": "MirrorSite",', "JSON"),
                ("[]", "object"),
            ]:
                with self.subTest(content=content):
                    path.write_text(content, encoding="utf-8")
                    with self.assertRaisesRegex(ConfigError, field):
                        load_config(path)

    def test_invalid_public_urls_are_rejected(self):
        from mirrorctl.config import ConfigError, validate_config

        for url in (
            "https://mirror:8082", "http:///mirror:8082", "http://user@mirror:8082",
            "http://mirror:0", "http://mirror:65536", "http://mirror:",
            "http://mirror:8082/pypi", "http://mirror:8082?", "http://mirror:8082#",
            "http://10.113.108.999:8082", "http://mirror site:8082", "http://[::1",
        ):
            with self.subTest(url=url):
                with self.assertRaisesRegex(ConfigError, "public_url"):
                    validate_config({"site_name": "MirrorSite", "public_url": url})

    def test_invalid_deployment_values_are_rejected(self):
        from mirrorctl.config import ConfigError, validate_config

        base = {"site_name": "MirrorSite", "public_url": "http://mirror:8082"}
        for key, value in (
            ("site_name", " "), ("root", "relative"), ("root", "/data/mirror-poc/new"),
            ("root", "/data/../data/mirror-poc"), ("nginx_binary", "/tmp/nginx\n"),
            ("nginx_binary", "/tmp/$nginx"), ("upstream_host", "0.0.0.0"),
            ("pypi_port", True), ("npm_port", "14873"), ("npm_port", 18080),
            ("pypi_port", 8082), ("listen_port", 8083),
            ("npm_prefix", "/pypi"), ("pypi_prefix", "/pypi.*/"),
        ):
            with self.subTest(key=key, value=value):
                with self.assertRaisesRegex(ConfigError, key):
                    validate_config({**base, key: value})

    def test_load_merges_optional_defaults_and_derives_public_port(self):
        from mirrorctl.config import load_config

        with TemporaryDirectory() as directory:
            path = Path(directory) / "mirror.json"
            path.write_text(json.dumps({
                "site_name": "测试镜像", "public_url": "http://mirror:9082/",
                "root": "/srv/mirror site",
            }), encoding="utf-8")
            config = load_config(path)
        self.assertEqual(config.listen_port, 9082)
        self.assertEqual(config.public_url, "http://mirror:9082")
        self.assertEqual(config.root, PurePosixPath("/srv/mirror site"))
        self.assertEqual(config.npm_port, 14873)


class TemplateTests(unittest.TestCase):
    def setUp(self):
        from mirrorctl.config import load_config
        from mirrorctl.templates import render_templates

        self.rendered = render_templates(load_config(PROJECT_ROOT / "config/mirror.json"))

    def test_nginx_method_guard_and_backend_routes(self):
        nginx = self.rendered["config/nginx.conf"]
        self.assertIn("worker_processes 2;", nginx)
        self.assertIn("listen 8082;", nginx)
        self.assertIn('root "/data/mirror-site/web";', nginx)
        self.assertIn('pid "/data/mirror-site/nginx/nginx.pid";', nginx)
        self.assertIn('error_log "/data/mirror-site/nginx/logs/error.log";', nginx)
        for temp in ("client_body", "proxy", "fastcgi", "uwsgi", "scgi"):
            self.assertIn(f'{temp}_temp_path "/data/mirror-site/nginx/temp/{temp}";', nginx)
        self.assertRegex(nginx, r"if \(\$request_method !~ \^\(GET\|HEAD\)\$\) \{\s+return 405;")
        self.assertRegex(nginx, r"location /pypi/ \{[^}]*proxy_pass http://127\.0\.0\.1:18080;")
        self.assertIn("location /npm/ {", nginx)
        self.assertIn("proxy_pass http://127.0.0.1:14873$npm_upstream_uri;", nginx)
        self.assertIn("map $request_uri $npm_upstream_uri {", nginx)
        self.assertIn("~^/npm(?<npm_raw_uri>/.*)$ $npm_raw_uri;", nginx)
        self.assertIn("proxy_set_header Host $mirror_host;", nginx)
        self.assertIn("default $http_host;", nginx)

    def test_verdaccio_uses_local_storage_and_denies_anonymous_writes_and_unpublish(self):
        verdaccio = self.rendered["config/verdaccio.yaml"]
        self.assertIn("listen: 127.0.0.1:14873\n", verdaccio)
        self.assertIn("url_prefix: /npm/\n", verdaccio)
        self.assertIn("uplinks: {}\n", verdaccio)
        self.assertNotRegex(verdaccio, r"(?m)^\s*proxy:")
        self.assertIn("web:\n  enable: false\n", verdaccio)
        self.assertIn("    max_users: -1\n", verdaccio)
        for pattern in ("@*/*", "**"):
            rule = (
                f"  '{pattern}':\n"
                "    access: $all\n"
                "    publish: mirror-import\n"
                "    unpublish: ':mirror-site-deny-unpublish'\n"
            )
            self.assertIn(rule, verdaccio)

    def test_systemd_units_use_private_paths_and_offline_pypi(self):
        pypi = self.rendered["deploy/systemd/mirror-site-pypi.service"]
        npm = self.rendered["deploy/systemd/mirror-site-npm.service"]
        nginx = self.rendered["deploy/systemd/mirror-site-nginx.service"]
        self.assertIn('--disable-fallback --server-base-url /pypi ', pypi)
        self.assertIn("-i 127.0.0.1 -p 18080", pypi)
        self.assertNotRegex(pypi, r"(?<!\S)(?:-a|-P|--authenticate|--passwords)(?=\s|=)")
        self.assertIn('ExecStart="/data/mirror-site/python/venv/bin/pypi-server"', pypi)
        self.assertIn('ExecStart="/data/mirror-site/runtime/node22/bin/node"', npm)
        self.assertIn("VERDACCIO_PUBLIC_URL=http://10.113.108.211:8082", npm)
        self.assertIn('ExecStartPre="/data/nginx/sbin/nginx" -p "/data/mirror-site/nginx/"', nginx)
        self.assertIn('-c "/data/mirror-site/config/nginx.conf"', nginx)
        self.assertIn(' -t\n', nginx)
        for directive in ("After", "Requires"):
            self.assertIn(f"{directive}=mirror-site-pypi.service mirror-site-npm.service\n", nginx)
        for contents in self.rendered.values():
            self.assertNotIn("/etc/nginx", contents)
            self.assertNotIn("/data/mirror-poc", contents)
            self.assertNotIn("\r", contents)
            self.assertNotRegex(contents, r"\$\{[a-z_]+\}")

    def test_rendered_configs_follow_overrides_together(self):
        from mirrorctl.config import validate_config
        from mirrorctl.templates import render_templates

        config = validate_config({
            "site_name": "MirrorSite", "public_url": "http://mirror:9082",
            "root": "/srv/mirror site", "nginx_binary": "/opt/nginx/sbin/nginx",
            "pypi_port": 28080, "pypi_prefix": "/python",
            "npm_port": 24873, "npm_prefix": "/node",
        })
        result = render_templates(config)
        nginx = result["config/nginx.conf"]
        self.assertIn("listen 9082;", nginx)
        self.assertIn('"mirror:9082"', nginx)
        self.assertIn('root "/srv/mirror site/web";', nginx)
        self.assertIn("location /python/ {", nginx)
        self.assertIn("proxy_pass http://127.0.0.1:28080;", nginx)
        self.assertIn("~^/node(?<npm_raw_uri>/.*)$", nginx)
        self.assertIn("proxy_pass http://127.0.0.1:24873$npm_upstream_uri;", nginx)
        self.assertIn('url_prefix: /node/', result["config/verdaccio.yaml"])
        self.assertIn('storage: "/srv/mirror site/npm/storage"', result["config/verdaccio.yaml"])
        self.assertIn("--server-base-url /python ", result["deploy/systemd/mirror-site-pypi.service"])
        self.assertIn("VERDACCIO_PUBLIC_URL=http://mirror:9082", result["deploy/systemd/mirror-site-npm.service"])
        self.assertIn('ExecStart="/opt/nginx/sbin/nginx"', result["deploy/systemd/mirror-site-nginx.service"])
