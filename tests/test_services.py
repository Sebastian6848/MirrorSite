import json
from http.server import BaseHTTPRequestHandler, HTTPServer
import os
import shlex
import shutil
import signal
from pathlib import Path
import socket
import subprocess
import sys
from tempfile import TemporaryDirectory
from threading import Thread
import time
import unittest
from unittest.mock import patch

from mirrorctl.config import validate_config
from mirrorctl.instance import initialize_instance
from mirrorctl import PROJECT_ROOT, services


def allocate_ports():
    sockets = [socket.socket() for _ in range(3)]
    try:
        for sock in sockets:
            sock.bind(("127.0.0.1", 0))
        return [sock.getsockname()[1] for sock in sockets]
    finally:
        for sock in sockets:
            sock.close()


@unittest.skipUnless(sys.platform == "linux", "service management requires Linux")
class ServiceTests(unittest.TestCase):
    def setUp(self):
        temporary = Path(self.enterContext(TemporaryDirectory())).resolve()
        temporary.chmod(0o711)
        self.root = temporary / "mirror site"
        public, pypi, npm = allocate_ports()
        self.config = validate_config({
            "site_name": "Test",
            "root": str(self.root),
            "public_url": f"http://mirror.invalid:{public}",
            "nginx_binary": str(temporary / "missing-nginx"),
            "pypi_port": pypi,
            "npm_port": npm,
        })
        initialize_instance(self.config)

    def serve(self, port, responses):
        requests = []

        class Handler(BaseHTTPRequestHandler):
            def respond(self):
                requests.append((self.command, self.path, self.headers["Host"]))
                status = responses.get((self.command, self.path), 404)
                self.send_response(status() if callable(status) else status)
                self.end_headers()

            do_GET = do_POST = do_PUT = do_DELETE = do_PATCH = respond

            def log_message(self, *_):
                pass

        server = HTTPServer(("127.0.0.1", port), Handler)
        worker = Thread(target=server.serve_forever, daemon=True)
        worker.start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        return requests

    def gateway_readiness_command(self):
        nginx_unit = self.root / "deploy/systemd/mirror-site-nginx.service"
        before_start = [line.removeprefix("ExecStartPre=") for line in nginx_unit.read_text().splitlines()
                        if line.startswith("ExecStartPre=")]
        self.assertEqual(len(before_start), 2, "Nginx must gate startup before checking its configuration")
        self.assertEqual(shlex.split(before_start[1])[-1], "-t")
        helper = self.root / "app/mirrorctl/readiness.py"
        helper.parent.mkdir(parents=True)
        shutil.copyfile(PROJECT_ROOT / "mirrorctl/readiness.py", helper)
        interpreter = self.root / "python/venv/bin/python"
        interpreter.parent.mkdir(parents=True)
        interpreter.symlink_to(sys.executable)
        return shlex.split(before_start[0])

    def test_systemd_gateway_preflight_retries_both_http_endpoints(self):
        # The requests reach the normal endpoints with overridden ports and PyPI prefix.
        self.config = validate_config({
            "site_name": "Test", "root": str(self.root.parent / "instance with spaces"),
            "public_url": self.config.public_url, "nginx_binary": str(self.config.nginx_binary),
            "pypi_port": self.config.pypi_port, "npm_port": self.config.npm_port,
            "pypi_prefix": "/python", "npm_prefix": "/node",
        })
        self.root = Path(self.config.root)
        initialize_instance(self.config)
        pypi_statuses = iter((503,))
        npm_statuses = iter((302, 302))
        pypi = self.serve(self.config.pypi_port, {("GET", "/python/simple/"): lambda: next(pypi_statuses, 200)})
        npm = self.serve(self.config.npm_port, {("GET", "/-/ping"): lambda: next(npm_statuses, 200)})
        result = subprocess.run(
            self.gateway_readiness_command(), cwd=self.root / "nginx", timeout=5,
            capture_output=True, text=True, env={**os.environ, "HTTP_PROXY": "http://127.0.0.1:1"},
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertGreaterEqual(pypi.count(("GET", "/python/simple/", f"127.0.0.1:{self.config.pypi_port}")), 2)
        self.assertEqual(npm, [("GET", "/-/ping", f"127.0.0.1:{self.config.npm_port}")] * 3)

    def test_systemd_gateway_preflight_fails_with_unready_backend(self):
        self.serve(self.config.pypi_port, {("GET", "/pypi/simple/"): 200})
        self.serve(self.config.npm_port, {("GET", "/-/ping"): 503})
        result = subprocess.run(
            self.gateway_readiness_command(), cwd=self.root / "nginx",
            timeout=25, capture_output=True, text=True,
        )
        self.assertNotEqual(result.returncode, 0)
        self.assertIn(f"127.0.0.1:{self.config.npm_port}/-/ping: HTTP 503", result.stderr)

    def launch_pypi_fixture(self):
        python = self.root / "python/venv/bin/python"
        python.parent.mkdir(parents=True)
        python.symlink_to(sys.executable)
        (self.root / "pypiserver.py").write_text(
            "from http.server import HTTPServer, BaseHTTPRequestHandler\n"
            "import sys\n"
            "class Handler(BaseHTTPRequestHandler):\n"
            "    def do_GET(self):\n"
            "        self.send_response(200 if self.path == '/pypi/simple/' else 404)\n"
            "        self.end_headers()\n"
            "HTTPServer(('127.0.0.1', int(sys.argv[sys.argv.index('-p') + 1])), "
            "Handler).serve_forever()\n",
            encoding="utf-8",
        )

    def systemd_fixture(self, *, deny_start=False, drop_in=False):
        active = set()
        events = []

        def run(argv, **_):
            action, *rest = argv[4:]
            unit = rest[-1]
            name = unit.removeprefix("mirror-site-").removesuffix(".service")
            if action == "show":
                fields = {
                    "Id": unit,
                    "LoadState": "loaded",
                    "ActiveState": "active" if name in active else "inactive",
                    "MainPID": "1000" if name in active else "0",
                    "FragmentPath": self.root / "deploy/systemd" / unit,
                    "DropInPaths": "/etc/systemd/system/override.conf" if drop_in else "",
                    "NeedDaemonReload": "no",
                    "UnitFileState": "enabled",
                }
                output = "\n".join(f"{key}={value}" for key, value in fields.items())
                return subprocess.CompletedProcess(argv, 0, output, "")
            events.append((action, name))
            if action == "start" and deny_start:
                return subprocess.CompletedProcess(argv, 1, "", "Interactive authentication required.")
            if action == "start":
                active.add(name)
            elif action == "stop":
                active.remove(name)
            else:
                self.fail(f"unexpected systemd action {action}")
            return subprocess.CompletedProcess(argv, 0, "", "")

        def probe(target):
            events.append(("probe", target.path))
            return {"ok": True, "path": target.path, "status": 200}

        self.enterContext(patch("mirrorctl.services.subprocess.run", side_effect=run))
        self.enterContext(patch("mirrorctl.services._probe", side_effect=probe))
        return events

    def test_systemd_waits_for_backends_and_stops_in_reverse_order(self):
        events = self.systemd_fixture()
        result = services.start(self.config)
        self.assertTrue(result["ok"])
        self.assertEqual(result["mode"], "systemd")
        self.assertTrue(services.status(self.config, "systemd")["services"]["nginx"]["enabled"])
        self.assertTrue(services.stop(self.config, "systemd")["ok"])
        self.assertEqual(events, [
            ("start", "pypi"), ("probe", "/pypi/simple/"),
            ("start", "npm"), ("probe", "/-/ping"),
            ("start", "nginx"), ("probe", "/"), ("probe", "/pypi/simple/"),
            ("probe", "/npm/-/ping"),
            ("stop", "nginx"), ("stop", "npm"), ("stop", "pypi"),
        ])

    def test_systemd_overrides_prevent_managing_the_installed_units(self):
        events = self.systemd_fixture(drop_in=True)
        with self.assertRaisesRegex(services.ServiceError, "installed definition"):
            services.stop(self.config, "systemd")
        self.assertEqual(services.status(self.config)["mode"], "background")
        self.assertEqual(events, [])

    def test_systemd_cli_recognizes_the_legacy_nginx_fragment(self):
        nginx_unit = self.root / "deploy/systemd/mirror-site-nginx.service"
        legacy = "".join(
            line for line in nginx_unit.read_text().splitlines(keepends=True)
            if not line.startswith("TimeoutStartSec=") and "readiness.py" not in line
        )
        nginx_unit.write_text(legacy)
        self.systemd_fixture()
        self.assertEqual(services.status(self.config, "systemd")["mode"], "systemd")
        nginx_unit.write_text(legacy.replace("KillMode=mixed", "KillMode=process"))
        with self.assertRaisesRegex(services.ServiceError, "installed definition"):
            services.status(self.config, "systemd")

    def test_auto_falls_back_when_systemd_cannot_authorize_start(self):
        self.launch_pypi_fixture()
        events = self.systemd_fixture(deny_start=True)
        with self.assertRaisesRegex(services.ServiceError, "npm.*No such file"):
            services.start(self.config)
        self.assertEqual(events[:2], [("start", "pypi"), ("probe", "/pypi/simple/")])

    def test_explicit_systemd_never_falls_back_after_permission_denial(self):
        events = self.systemd_fixture(deny_start=True)
        with self.assertRaisesRegex(services.ServiceError, "authentication required"):
            services.start(self.config, "systemd")
        self.assertEqual(events, [("start", "pypi")])

    def test_health_probes_backends_and_public_write_boundaries_directly(self):
        pypi_port = self.serve(self.config.pypi_port, {("GET", "/pypi/simple/"): 200})
        npm_port = self.serve(self.config.npm_port, {("GET", "/-/ping"): 200})
        public_pypi, public_npm = "/pypi/simple/", "/npm/-/ping"
        routes = {("GET", path): 200 for path in ("/", public_pypi, public_npm)}
        routes.update({(method, path): 405 for method in ("POST", "PUT", "DELETE", "PATCH")
                       for path in ("/", public_pypi, public_npm)})
        gateway = self.serve(self.config.listen_port, routes)
        with patch.dict(os.environ, {"HTTP_PROXY": "http://127.0.0.1:1"}):
            self.assertTrue(services.health(self.config)["ok"])
        self.assertIn(("GET", "/pypi/simple/", f"127.0.0.1:{self.config.pypi_port}"), pypi_port)
        self.assertIn(("GET", "/-/ping", f"127.0.0.1:{self.config.npm_port}"), npm_port)
        self.assertIn(("GET", "/", f"mirror.invalid:{self.config.listen_port}"), gateway)

        routes["PUT", public_npm] = 200
        self.assertFalse(services.health(self.config)["ok"])

    def test_start_refuses_to_adopt_existing_listener(self):
        requests = self.serve(self.config.pypi_port, {("GET", "/pypi/simple/"): 200})
        with self.assertRaisesRegex(services.ServiceError, "pypi.*occupied"):
            services.start(self.config, "background")
        self.assertFalse(services.status(self.config, "background")["ok"])
        self.assertEqual(requests, [])

    def test_start_rolls_back_a_new_backend_when_the_next_service_fails(self):
        self.launch_pypi_fixture()
        with self.assertRaisesRegex(services.ServiceError, "npm"):
            services.start(self.config, "background")
        report = services.status(self.config, "background")
        self.assertEqual(report["services"]["pypi"]["state"], "stopped")
        pypi_log = self.root / "private/pypi.log"
        self.assertIn("GET /pypi/simple/", pypi_log.read_text(encoding="utf-8"))
        with socket.socket() as sock:
            self.assertNotEqual(sock.connect_ex(("127.0.0.1", self.config.pypi_port)), 0)

    def test_start_rolls_back_a_new_backend_that_ignores_sigterm(self):
        self.launch_pypi_fixture()
        module = self.root / "pypiserver.py"
        module.write_text("import signal\nsignal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
                          + module.read_text(encoding="utf-8"), encoding="utf-8")
        record = self.root / "private/pypi.pid.json"

        def cleanup():
            if record.exists():
                data = json.loads(record.read_text(encoding="utf-8"))
                pidfd = os.pidfd_open(data["pid"])
                try:
                    signal.pidfd_send_signal(pidfd, signal.SIGKILL)
                    os.waitpid(data["pid"], 0)
                finally:
                    os.close(pidfd)

        self.addCleanup(cleanup)
        with patch("mirrorctl.services.STOP_TIMEOUT", 0.2):
            with self.assertRaisesRegex(services.ServiceError, "npm"):
                services.start(self.config, "background")
        self.assertFalse(record.exists())
        self.assertEqual(services.status(self.config, "background")["services"]["pypi"]["state"], "stopped")

    def test_auto_prefers_matching_systemd_when_only_old_boot_records_exist(self):
        record = self.root / "private/pypi.pid.json"
        record.write_text(json.dumps({
            "pid": 999, "boot_id": "previous-boot", "start_time": 123,
            "executable": [4, 5], "launch_fd": [3, 6, 7],
        }), encoding="utf-8")
        record.chmod(0o600)
        self.systemd_fixture()
        self.assertEqual(services.status(self.config)["mode"], "systemd")

    def pypi_command(self):
        return [
            self.root / "python/venv/bin/python", "-m", "pypiserver", "run",
            "-i", "127.0.0.1", "-p", str(self.config.pypi_port), "--disable-fallback",
            "--server-base-url", "/pypi", self.root / "python/packages",
        ]

    def test_stop_cannot_adopt_an_external_copy_of_the_correct_command(self):
        self.launch_pypi_fixture()
        process = subprocess.Popen(
            self.pypi_command(), cwd=self.root, start_new_session=True,
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.addCleanup(process.wait, 5)
        self.addCleanup(process.terminate)
        self.wait_for_listener(self.config.pypi_port)
        self.forge_record(process.pid)

        with self.assertRaisesRegex(services.ServiceError, "pypi.*identity"):
            services.stop(self.config, "background")
        self.assertIsNone(process.poll())

    def test_stop_refuses_a_process_that_does_not_own_the_configured_port(self):
        self.launch_pypi_fixture()
        self.serve(self.config.pypi_port, {("GET", "/pypi/simple/"): 200})
        other_port = allocate_ports()[0]
        module = self.root / "pypiserver.py"
        script = module.read_text(encoding="utf-8").replace(
            "int(sys.argv[sys.argv.index('-p') + 1])", str(other_port),
        )
        module.write_text(script, encoding="utf-8")

        with os.fdopen(os.memfd_create("mirror-site-pypi"), "rb") as launch:
            process = subprocess.Popen(
                self.pypi_command(), cwd=self.root, start_new_session=True, pass_fds=(launch.fileno(),),
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            )
            self.addCleanup(process.wait, 5)
            self.addCleanup(process.terminate)
            self.wait_for_listener(other_port)
            info = os.fstat(launch.fileno())
            self.forge_record(process.pid, [launch.fileno(), info.st_dev, info.st_ino])

        with self.assertRaisesRegex(services.ServiceError, "pypi.*does not own"):
            services.stop(self.config, "background")
        self.assertIsNone(process.poll())

    def wait_for_listener(self, port):
        for _ in range(40):
            with socket.socket() as sock:
                if sock.connect_ex(("127.0.0.1", port)) == 0:
                    return
            time.sleep(0.025)
        self.fail("process did not acquire the test port")

    def forge_record(self, pid, launch_fd=None):
        filename = self.root / "private/pypi.pid.json"
        filename.write_text(json.dumps({
            "pid": pid,
            "boot_id": Path("/proc/sys/kernel/random/boot_id").read_text().strip(),
            "start_time": int(Path(f"/proc/{pid}/stat").read_text().rsplit(") ", 1)[1].split()[19]),
            "executable": [os.stat(f"/proc/{pid}/exe").st_dev, os.stat(f"/proc/{pid}/exe").st_ino],
            "launch_fd": launch_fd or [3, 6, 7],
        }), encoding="utf-8")
        filename.chmod(0o600)

    def test_stop_refuses_to_signal_a_forged_live_record(self):
        process = subprocess.Popen(
            [sys.executable, "-m", "http.server", str(self.config.pypi_port), "--bind", "127.0.0.1"],
            cwd=self.root, start_new_session=True,
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )

        def cleanup():
            process.terminate()
            process.wait(5)

        self.addCleanup(cleanup)
        self.wait_for_listener(self.config.pypi_port)
        self.forge_record(process.pid)

        with self.assertRaisesRegex(services.ServiceError, "pypi.*identity"):
            services.stop(self.config, "background")
        self.assertIsNone(process.poll())


if __name__ == "__main__":
    unittest.main()
