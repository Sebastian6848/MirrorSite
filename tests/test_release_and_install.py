"""Tests for the minimal test batch, release packager, readonly preflight, and idempotent installer."""

from contextlib import ExitStack
import fcntl
import hashlib
import json
import os
from pathlib import Path
import shutil
import shlex
import socket
import stat
import subprocess
import sys
import tarfile
from tempfile import TemporaryDirectory
import unittest

from mirrorctl.batch import open_batch
from tests.gateway_fixture import DIST, NODE, PROJECT, request, runtime
from tests.test_phase3_integration import ManagedGateway


BOOTSTRAP_ARCHIVE = DIST / "mirror-bootstrap-v1.tar.gz"
VERSION = (PROJECT / "VERSION").read_text(encoding="utf-8").strip()


def _wheelhouse_env() -> dict[str, str]:
    env = dict(os.environ)
    packaging_whl = DIST / "mirror-bootstrap-v1/pypiserver/wheelhouse/packaging-26.3-py3-none-any.whl"
    if packaging_whl.exists():
        existing = env.get("PYTHONPATH", "")
        env["PYTHONPATH"] = f"{packaging_whl}:{existing}" if existing else str(packaging_whl)
    return env


@unittest.skipUnless(sys.platform == "linux", "release and install scripts require Linux")
class ReleasePackagerAndMinimalBatchTests(unittest.TestCase):
    def test_minimal_test_batch_is_valid_deterministic_and_installable(self):
        with TemporaryDirectory() as tmp1, TemporaryDirectory() as tmp2:
            out1 = Path(tmp1)
            out2 = Path(tmp2)
            env = _wheelhouse_env()
            for out in (out1, out2):
                res = subprocess.run(
                    [sys.executable, str(PROJECT / "scripts/build_minimal_test_batch.py"), "--output-dir", str(out)],
                    cwd=PROJECT, env=env, capture_output=True, text=True, check=False,
                )
                self.assertEqual(res.returncode, 0, res.stderr)

            tar1 = out1 / f"mirror-test-minimal-v{VERSION}.tar.gz"
            tar2 = out2 / f"mirror-test-minimal-v{VERSION}.tar.gz"
            self.assertEqual(hashlib.sha256(tar1.read_bytes()).hexdigest(),
                             hashlib.sha256(tar2.read_bytes()).hexdigest())
            sidecar = tar1.with_name(tar1.name + ".sha256")
            self.assertEqual(
                sidecar.read_text(encoding="ascii").strip(),
                f"{hashlib.sha256(tar1.read_bytes()).hexdigest()}  {tar1.name}",
            )
            with open_batch(tar1) as batch:
                names = {(a.kind, a.name, a.version) for a in batch.artifacts}
                self.assertIn(("python", "mirror-smoke-core", "1.0.0"), names)
                self.assertIn(("python", "mirror-smoke-app", "1.0.0"), names)
                self.assertIn(("python", "mirror-smoke-cli", "1.2.0"), names)
                self.assertIn(("npm", "mirror-smoke-base", "1.0.0"), names)
                self.assertIn(("npm", "mirror-smoke-kit", "1.1.0"), names)
                self.assertIn(("npm", "@mirrorsite/smoke-scoped", "1.0.0"), names)
                self.assertIn(("npm", "@mirrorsite/smoke-scoped", "2.0.0-alpha.1"), names)

            g = ManagedGateway(self.enterContext(ExitStack()))
            self.assertEqual(g.cli("import", tar1)["status"], "completed")
            g.cli("rebuild-index")

            py_target = g.work / "pip-smoke"
            g.run(g.python, "-m", "pip", "install", "--no-cache-dir", "--only-binary=:all:",
                  "--target", py_target, "--trusted-host", "localhost",
                  "--index-url", g.origin + "/pypi/simple/", "mirror-smoke-cli==1.2.0")
            self.assertEqual(
                g.run(g.python, "-S", "-c", "import mirror_smoke_cli; print(mirror_smoke_cli.VALUE)",
                      cwd=py_target).strip(),
                "core-1.0.0+app-1.0.0+cli-1.2.0",
            )

            npm_client = g.work / "npm-smoke"
            npm_client.mkdir()
            g.run(g.node, g.npm, "install", "--cache", npm_client / "cache", "--fetch-retries=0",
                  "--registry", g.origin + "/npm/", "--ignore-scripts", "--no-fund", "--no-audit",
                  "@mirrorsite/smoke-scoped", cwd=npm_client)
            self.assertEqual(
                g.run(g.node, "-e", "console.log(JSON.stringify(require('@mirrorsite/smoke-scoped')))",
                      cwd=npm_client).strip(),
                '{"base":"1.0.0","kit":"1.1.0","scoped":"1.0.0"}',
            )

    def test_release_packager_builds_verified_bundle_from_bootstrap(self):
        node_bin = runtime("NODE", NODE / "bin/node", "node").parent
        with TemporaryDirectory() as tmp:
            out = Path(tmp) / "dist"
            cmd = [
                "bash", str(PROJECT / "scripts/build_release.sh"),
                "--output-dir", str(out),
                "--bootstrap-archive", str(BOOTSTRAP_ARCHIVE),
                "--build-node-bin", str(node_bin),
            ]
            res = subprocess.run(cmd, cwd=PROJECT, capture_output=True, text=True, check=False)
            self.assertEqual(res.returncode, 0, res.stderr + res.stdout)

            archive = out / f"mirror-server-v{VERSION}.tar.gz"
            sidecar = out / f"mirror-server-v{VERSION}.tar.gz.sha256"
            minimal = out / f"mirror-test-minimal-v{VERSION}.tar.gz"
            self.assertTrue(archive.is_file())
            self.assertTrue(sidecar.is_file())
            self.assertTrue(minimal.is_file())
            chk = subprocess.run(["sha256sum", "-c", sidecar.name], cwd=out,
                                 capture_output=True, text=True, check=False)
            self.assertEqual(chk.returncode, 0, chk.stderr)

            # Second build in the same output directory must refuse to overwrite.
            again = subprocess.run(cmd, cwd=PROJECT, capture_output=True, text=True, check=False)
            self.assertNotEqual(again.returncode, 0)

            unpack = Path(tmp) / "unpacked"
            unpack.mkdir()
            with tarfile.open(archive, "r:gz") as tf:
                names = tf.getnames()
                tf.extractall(unpack, filter="data")
            bundle = unpack / f"mirror-server-v{VERSION}"
            for forbidden in ("__pycache__", "private/", "htpasswd", "nginx/sbin", ".log"):
                self.assertFalse(any(forbidden in n for n in names), f"Unexpected {forbidden} in release")
            for required in (
                "VERSION", "manifests/SHA256SUMS", "manifests/versions.txt",
                "runtime/node-v22.23.3-linux-arm64.tar.xz", "runtime/SHASUMS256.txt",
                "web/index.html", "web/styles.css", "web/app.js",
                "scripts/preflight.sh", "scripts/install.sh",
                "docs/README.md", "docs/03-poc-cutover-and-rollback.md",
            ):
                self.assertTrue((bundle / required).is_file(), f"Missing {required} in release")
            verify = subprocess.run(["sha256sum", "-c", "manifests/SHA256SUMS", "--status"],
                                    cwd=bundle, capture_output=True, text=True, check=False)
            self.assertEqual(verify.returncode, 0, verify.stderr)


@unittest.skipUnless(sys.platform == "linux", "preflight and installer require Linux")
class PreflightAndInstallerTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp_ctx = TemporaryDirectory(prefix="mirrorsite-rel-")
        cls.base = Path(cls.tmp_ctx.name).resolve()
        cls.base.chmod(0o711)
        cls.nginx = runtime("NGINX", None, "nginx")
        cls.node_bin = runtime("NODE", NODE / "bin/node", "node").parent
        dist_dir = cls.base / "dist"
        res = subprocess.run(
            [
                "bash", str(PROJECT / "scripts/build_release.sh"),
                "--output-dir", str(dist_dir),
                "--bootstrap-archive", str(BOOTSTRAP_ARCHIVE),
                "--build-node-bin", str(cls.node_bin),
            ],
            cwd=PROJECT, capture_output=True, text=True, check=False,
        )
        if res.returncode != 0:
            raise RuntimeError(f"build_release.sh failed:\n{res.stdout}\n{res.stderr}")
        cls.archive = dist_dir / f"mirror-server-v{VERSION}.tar.gz"
        cls.minimal_batch = dist_dir / f"mirror-test-minimal-v{VERSION}.tar.gz"
        cls.bundle_parent = cls.base / "extracted"
        cls.bundle_parent.mkdir()
        with tarfile.open(cls.archive, "r:gz") as tf:
            tf.extractall(cls.bundle_parent, filter="data")
        cls.bundle = cls.bundle_parent / f"mirror-server-v{VERSION}"

    @classmethod
    def tearDownClass(cls):
        cls.tmp_ctx.cleanup()

    def _free_ports(self):
        socks = []
        ports = []
        for _ in range(3):
            s = socket.socket()
            s.bind(("127.0.0.1", 0))
            socks.append(s)
            ports.append(s.getsockname()[1])
        for s in socks:
            s.close()
        return ports

    def _make_fake_proc(self, proc_dir: Path, port: int, cmdline: str) -> None:
        net = proc_dir / "net"
        net.mkdir(parents=True, exist_ok=True)
        inode = "999991"
        (net / "tcp").write_text(
            "  sl  local_address rem_address   st tx_queue rx_queue tr tm->when retrnsmt   uid  timeout inode\n"
            f"   0: 00000000:{port:04X} 00000000:0000 0A 00000000:00000000 00:00000000 00000000  1000        0 {inode} 1\n",
            encoding="ascii",
        )
        (net / "tcp6").write_text("  sl  local_address\n", encoding="ascii")
        pid_dir = proc_dir / "42424"
        (pid_dir / "fd").mkdir(parents=True)
        (pid_dir / "fd/0").symlink_to(f"socket:[{inode}]")
        (pid_dir / "exe").symlink_to("/usr/bin/python3")
        (pid_dir / "cmdline").write_bytes(cmdline.encode("utf-8") + b"\0")

    def _install_command(self, root, ports):
        p_listen, p_pypi, p_npm = ports
        return [
            "bash", str(self.bundle / "scripts/install.sh"),
            "--allow-non-kylin", "--allow-host-arch", "--host-node-bin", str(self.node_bin),
            "--root", str(root), "--public-url", f"http://localhost:{p_listen}",
            "--pypi-port", str(p_pypi), "--npm-port", str(p_npm),
            "--nginx-binary", str(self.nginx),
        ]

    def test_preflight_leaves_fresh_release_without_python_cache(self):
        work = Path(self.enterContext(TemporaryDirectory())).resolve()
        with tarfile.open(self.archive, "r:gz") as tf:
            tf.extractall(work, filter="data")
        bundle = work / self.bundle.name
        root = work / "site"
        p_listen, p_pypi, p_npm = self._free_ports()
        env = {name: value for name, value in os.environ.items()
               if name not in {"PYTHONDONTWRITEBYTECODE", "PYTHONPYCACHEPREFIX"}}
        check = subprocess.run(
            ["bash", str(bundle / "scripts/preflight.sh"), "--allow-non-kylin", "--allow-host-arch",
             "--root", str(root), "--public-url", f"http://localhost:{p_listen}",
             "--pypi-port", str(p_pypi), "--npm-port", str(p_npm), "--nginx-binary", str(self.nginx)],
            cwd=work, env=env, capture_output=True, text=True, check=False,
        )
        self.assertEqual(check.returncode, 0, check.stderr + check.stdout)
        self.assertFalse(root.exists())
        self.assertEqual(list(bundle.rglob("__pycache__")), [])

    def test_installer_leaves_completed_marker_untouched_on_lock_contention(self):
        work = Path(self.enterContext(TemporaryDirectory())).resolve()
        root = work / "site"
        root.mkdir()
        marker = root / ".mirrorsite-install.json"
        payload = b'{"status":"completed", "version":"1.0.0", "steps":{"init":"done"}}\n'
        marker.write_bytes(payload)
        descriptor = os.open(root, os.O_RDONLY | os.O_DIRECTORY)
        self.addCleanup(os.close, descriptor)
        fcntl.flock(descriptor, fcntl.LOCK_EX)

        result = subprocess.run(self._install_command(root, self._free_ports()),
                                cwd=work, capture_output=True, text=True, check=False)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("holds the lock", result.stderr)
        self.assertEqual(marker.read_bytes(), payload)
        self.assertEqual(list(root.iterdir()), [marker])

    def test_installer_holds_instance_lock_through_init_and_completion(self):
        work = Path(self.enterContext(TemporaryDirectory())).resolve()
        work.chmod(0o711)
        root = work / "site"
        tools = work / "tools"
        tools.mkdir()
        unlocked = work / "unlocked-during-init"
        openssl = tools / "openssl"
        openssl.write_text(
            f"#!/bin/bash\nif [[ -f {shlex.quote(str(root / '.mirrorsite-install.json'))} ]]; then\n"
            f"  flock -n {shlex.quote(str(root))} touch {shlex.quote(str(unlocked))}\nfi\n"
            f"exec {shlex.quote(shutil.which('openssl'))} \"$@\"\n", encoding="utf-8",
        )
        openssl.chmod(0o755)
        # Probe the lock while the installer records init's transitions as well as during init.
        python3 = tools / "python3"
        python3.write_text(
            "#!/bin/bash\n"
            "if [[ $# == 6 && $4 == init ]]; then\n"
            f"  flock -n {shlex.quote(str(root))} touch {shlex.quote(str(unlocked))}\nfi\n"
            f"exec {shlex.quote(shutil.which('python3'))} \"$@\"\n", encoding="utf-8",
        )
        python3.chmod(0o755)
        result = subprocess.run(self._install_command(root, self._free_ports()), cwd=work,
                                env={**os.environ, "PATH": f"{tools}:{os.environ['PATH']}"},
                                capture_output=True, text=True, check=False)
        self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
        self.assertTrue((root / "private/npm-import.json").is_file())
        self.assertFalse(unlocked.exists())

    def test_systemd_registration_rejects_poc_ports_before_writing(self):
        work = Path(self.enterContext(TemporaryDirectory())).resolve()
        work.chmod(0o711)
        root, units, proc = work / "site", work / "units", work / "proc"
        ports = self._free_ports()
        self._make_fake_proc(proc, ports[1], "/data/mirror-poc/scripts/pypiserver")

        result = subprocess.run(
            [*self._install_command(root, ports), "--enable-systemd", "--systemd-dir", str(units)],
            cwd=work, env={**os.environ, "MIRRORSITE_PROC_ROOT": str(proc)},
            capture_output=True, text=True, check=False,
        )
        self.assertNotEqual(result.returncode, 0)
        self.assertIn(f"Port {ports[1]} (pypi) is still occupied by Mirror-PoC", result.stderr)
        self.assertFalse(root.exists())
        self.assertFalse(units.exists())

    def test_systemd_registration_preserves_foreign_units(self):
        work = Path(self.enterContext(TemporaryDirectory())).resolve()
        work.chmod(0o711)
        root, units = work / "site", work / "units"
        units.mkdir()
        foreign = units / "mirror-site-npm.service"
        foreign.write_bytes(b"# site managed by another administrator\n")

        result = subprocess.run(
            [*self._install_command(root, self._free_ports()), "--enable-systemd", "--systemd-dir", str(units)],
            cwd=work, capture_output=True, text=True, check=False,
        )
        self.assertNotEqual(result.returncode, 0, result.stderr + result.stdout)
        self.assertEqual(foreign.read_bytes(), b"# site managed by another administrator\n")
        self.assertEqual(list(units.iterdir()), [foreign])

    def test_installer_refreshes_the_exact_legacy_nginx_unit(self):
        work = Path(self.enterContext(TemporaryDirectory())).resolve()
        work.chmod(0o711)
        root, units = work / "site", work / "units"
        cmd = self._install_command(root, self._free_ports())
        installed = subprocess.run(cmd, cwd=work, capture_output=True, text=True, check=False)
        self.assertEqual(installed.returncode, 0, installed.stderr + installed.stdout)

        local_unit = root / "deploy/systemd/mirror-site-nginx.service"
        current = local_unit.read_bytes()
        self.assertIn(b"/app/mirrorctl/readiness.py", current)
        legacy = b"".join(line for line in current.splitlines(keepends=True)
                          if b"/app/mirrorctl/readiness.py" not in line and not line.startswith(b"TimeoutStartSec="))
        local_unit.write_bytes(legacy)
        units.mkdir()
        registered = units / local_unit.name
        registered.write_bytes(legacy)

        refreshed = subprocess.run([*cmd, "--systemd-dir", str(units)], cwd=work,
                                   capture_output=True, text=True, check=False)
        self.assertEqual(refreshed.returncode, 0, refreshed.stderr + refreshed.stdout)
        self.assertEqual(local_unit.read_bytes(), current)
        self.assertEqual(registered.read_bytes(), legacy)

        enabled = subprocess.run([*cmd, "--enable-systemd", "--systemd-dir", str(units)], cwd=work,
                                 capture_output=True, text=True, check=False)
        self.assertEqual(enabled.returncode, 0, enabled.stderr + enabled.stdout)
        self.assertEqual(registered.read_bytes(), current)

    def test_start_modes_use_existing_management_without_registering_units(self):
        work = Path(self.enterContext(TemporaryDirectory())).resolve()
        work.chmod(0o711)
        root, units, tools = work / "site", work / "units", work / "tools"
        tools.mkdir()
        systemctl = tools / "systemctl"
        systemctl.write_text(
            "#!/bin/bash\nprintf '%s\\n' 'systemd unavailable in fixture' >&2\nexit 1\n",
            encoding="utf-8",
        )
        systemctl.chmod(0o755)
        (tools / "sitecustomize.py").write_text(
            f"import os\nos.defpath = {f'{tools}:{os.defpath}'!r}\n", encoding="utf-8",
        )
        env = {**os.environ, "PYTHONPATH": str(tools)}
        ports = self._free_ports()
        cmd = [*self._install_command(root, ports), "--systemd-dir", str(units)]
        installed = subprocess.run(cmd, cwd=work, env=env, capture_output=True, text=True, check=False)
        self.assertEqual(installed.returncode, 0, installed.stderr + installed.stdout)
        gateway_cfg = root / "config/nginx.conf"
        gateway_cfg.write_text(gateway_cfg.read_text(encoding="utf-8").replace(
            f"listen {ports[0]};", f"listen 127.0.0.1:{ports[0]};"
        ), encoding="utf-8")
        explicit = subprocess.run([*cmd, "--start", "--mode", "systemd"], cwd=work, env=env,
                                  capture_output=True, text=True, check=False)
        self.assertNotEqual(explicit.returncode, 0)
        self.assertIn("systemd unavailable in fixture", explicit.stderr)
        self.assertFalse(units.exists())

        try:
            auto = subprocess.run([*cmd, "--start"], cwd=work, env=env,
                                  capture_output=True, text=True, check=False)
            self.assertEqual(auto.returncode, 0, auto.stderr + auto.stdout)
            self.assertIn('"mode": "background"', auto.stdout)
            self.assertFalse(units.exists())
        finally:
            subprocess.run([str(root / "bin/mirrorctl"), "stop", "--root", str(root), "--mode", "background"],
                           cwd=work, env=env, capture_output=True, text=True, check=False)

    def test_preflight_is_readonly_and_classifies_port_occupants(self):
        with TemporaryDirectory() as tmp:
            work = Path(tmp).resolve()
            root = work / "mirror site"
            p_listen, p_pypi, p_npm = self._free_ports()

            # Non-kylin / non-aarch64 hosts must fail strict default preflight on x86_64/Ubuntu.
            strict = subprocess.run(
                [
                    "bash", str(self.bundle / "scripts/preflight.sh"),
                    "--root", str(root), "--public-url", f"http://127.0.0.1:{p_listen}",
                    "--listen-port", str(p_listen), "--pypi-port", str(p_pypi), "--npm-port", str(p_npm),
                    "--nginx-binary", str(self.nginx),
                ],
                capture_output=True, text=True, check=False,
            )
            if os.uname().machine != "aarch64":
                self.assertNotEqual(strict.returncode, 0)

            # Free ports with test overrides succeed and do NOT create root.
            ok = subprocess.run(
                [
                    "bash", str(self.bundle / "scripts/preflight.sh"),
                    "--allow-non-kylin", "--allow-host-arch",
                    "--root", str(root), "--public-url", f"http://127.0.0.1:{p_listen}",
                    "--listen-port", str(p_listen), "--pypi-port", str(p_pypi), "--npm-port", str(p_npm),
                    "--nginx-binary", str(self.nginx),
                ],
                capture_output=True, text=True, check=False,
            )
            self.assertEqual(ok.returncode, 0, ok.stderr + ok.stdout)
            self.assertFalse(root.exists(), "preflight must be strictly read-only")
            self.assertIn("Host identity:", ok.stdout)

            # Simulated Mirror-PoC occupant: warns with exit 0 by default, fails with --require-ports-free.
            poc_proc = work / "proc-poc"
            self._make_fake_proc(poc_proc, p_listen, "/data/mirror-poc/runtime/nginx -c poc.conf")
            env_poc = {**os.environ, "MIRRORSITE_PROC_ROOT": str(poc_proc)}
            base_cmd = [
                "bash", str(self.bundle / "scripts/preflight.sh"),
                "--allow-non-kylin", "--allow-host-arch",
                "--root", str(root), "--public-url", f"http://127.0.0.1:{p_listen}",
                "--listen-port", str(p_listen), "--pypi-port", str(p_pypi), "--npm-port", str(p_npm),
                "--nginx-binary", str(self.nginx),
            ]
            poc_warn = subprocess.run(base_cmd, env=env_poc, capture_output=True, text=True, check=False)
            self.assertEqual(poc_warn.returncode, 0, poc_warn.stderr + poc_warn.stdout)
            self.assertIn("Mirror-PoC", poc_warn.stdout)
            poc_strict = subprocess.run([*base_cmd, "--require-ports-free"], env=env_poc,
                                        capture_output=True, text=True, check=False)
            self.assertNotEqual(poc_strict.returncode, 0)

            # Simulated unknown occupant: always fails.
            unk_proc = work / "proc-unk"
            self._make_fake_proc(unk_proc, p_listen, "/opt/other-app/server --port 8082")
            unk_res = subprocess.run(base_cmd, env={**os.environ, "MIRRORSITE_PROC_ROOT": str(unk_proc)},
                                     capture_output=True, text=True, check=False)
            self.assertNotEqual(unk_res.returncode, 0)
            self.assertIn("unknown process", unk_res.stderr + unk_res.stdout)

            # Unknown non-empty directory must fail preflight.
            root.mkdir()
            (root / "stranger.txt").write_text("unrelated", encoding="utf-8")
            bad_dir = subprocess.run(base_cmd, capture_output=True, text=True, check=False)
            self.assertNotEqual(bad_dir.returncode, 0)

    def test_installer_rejects_unknown_dir_resumes_interruptions_reinstalls_and_runs(self):
        with TemporaryDirectory() as tmp:
            work = Path(tmp).resolve()
            work.chmod(0o711)
            p_listen, p_pypi, p_npm = self._free_ports()

            # 1. Refuse unknown non-empty directory without modifying it.
            unknown_dir = work / "unknown"
            unknown_dir.mkdir()
            (unknown_dir / "keep.txt").write_text("important", encoding="utf-8")
            refuse = subprocess.run(
                [
                    "bash", str(self.bundle / "scripts/install.sh"),
                    "--allow-non-kylin", "--allow-host-arch",
                    "--host-node-bin", str(self.node_bin),
                    "--root", str(unknown_dir), "--public-url", f"http://localhost:{p_listen}",
                    "--listen-port", str(p_listen), "--pypi-port", str(p_pypi), "--npm-port", str(p_npm),
                    "--nginx-binary", str(self.nginx),
                ],
                capture_output=True, text=True, check=False,
            )
            self.assertNotEqual(refuse.returncode, 0)
            self.assertEqual([p.name for p in unknown_dir.iterdir()], ["keep.txt"])

            # 2. Fresh install (default: does not start services).
            root = work / "site"
            systemd_dir = work / "systemd-units"
            base_install = [
                "bash", str(self.bundle / "scripts/install.sh"),
                "--allow-non-kylin", "--allow-host-arch",
                "--host-node-bin", str(self.node_bin),
                "--root", str(root), "--public-url", f"http://localhost:{p_listen}",
                "--listen-port", str(p_listen), "--pypi-port", str(p_pypi), "--npm-port", str(p_npm),
                "--nginx-binary", str(self.nginx),
            ]
            fresh = subprocess.run(base_install, capture_output=True, text=True, check=False)
            self.assertEqual(fresh.returncode, 0, fresh.stderr + fresh.stdout)
            self.assertTrue((root / "bin/mirrorctl").is_file())
            self.assertEqual(stat.S_IMODE((root / "private/npm-import.json").stat().st_mode), 0o600)
            self.assertEqual(stat.S_IMODE((root / "npm/htpasswd").stat().st_mode), 0o600)
            marker = json.loads((root / ".mirrorsite-install.json").read_text(encoding="utf-8"))
            self.assertEqual(marker["status"], "completed")
            ver = subprocess.run([str(root / "bin/mirrorctl"), "version"],
                                 capture_output=True, text=True, check=False)
            self.assertEqual(ver.returncode, 0, ver.stderr)
            self.assertEqual(ver.stdout.strip(), VERSION)
            # Default install leaves ports unused.
            self.assertFalse((root / "private/nginx.pid.json").exists())

            # Follow the installer cutover hint from outside the bundle using non-default instance ports.
            ports_free = next(line.split("ports free: ", 1)[1] for line in fresh.stdout.splitlines()
                              if "ports free: " in line)
            check = subprocess.run([*shlex.split(ports_free), "--allow-non-kylin", "--allow-host-arch"],
                                   cwd=work, capture_output=True, text=True, check=False)
            self.assertEqual(check.returncode, 0, check.stderr + check.stdout)
            self.assertIn("Bundle manifests/SHA256SUMS verified", check.stdout)
            for port in (p_listen, p_pypi, p_npm):
                self.assertIn(f"Port {port} (", check.stdout)

            # 3. Simulated interruption across Node, venv, Verdaccio + same-version reinstall preservation.
            saved_cred = (root / "private/npm-import.json").read_bytes()
            saved_htpasswd = (root / "npm/htpasswd").read_bytes()
            (root / "python/packages/keep.whl").write_bytes(b"wheel-sentinel")
            (root / "npm/storage/keep.json").write_bytes(b"{}")
            (root / "web/inventory.json").write_text('{"keep":true}', encoding="utf-8")
            (root / "web/index.html").write_text("stale", encoding="utf-8")
            (root / "runtime/node22/.mirrorsite-node-ready").unlink()
            (root / "runtime/node22/partial-trash").write_text("half", encoding="utf-8")
            shutil.rmtree(root / "python/venv/lib")
            shutil.rmtree(root / "npm/app/node_modules")

            resumed = subprocess.run(
                [*base_install, "--enable-systemd", "--systemd-dir", str(systemd_dir)],
                capture_output=True, text=True, check=False,
            )
            self.assertEqual(resumed.returncode, 0, resumed.stderr + resumed.stdout)
            self.assertFalse((root / "runtime/node22/partial-trash").exists())
            self.assertEqual((root / "private/npm-import.json").read_bytes(), saved_cred)
            self.assertEqual((root / "npm/htpasswd").read_bytes(), saved_htpasswd)
            self.assertEqual((root / "python/packages/keep.whl").read_bytes(), b"wheel-sentinel")
            self.assertEqual((root / "npm/storage/keep.json").read_bytes(), b"{}")
            self.assertEqual((root / "web/inventory.json").read_text(encoding="utf-8"), '{"keep":true}')
            self.assertEqual((root / "web/index.html").read_bytes(), (self.bundle / "web/index.html").read_bytes())
            self.assertTrue((systemd_dir / "mirror-site-nginx.service").is_file())

            # Remove test sentinels before booting real services.
            (root / "python/packages/keep.whl").unlink()
            (root / "npm/storage/keep.json").unlink()
            (root / "web/inventory.json").unlink()

            # 4. Reject conflicting settings on existing instance.
            conflict = subprocess.run(
                [
                    "bash", str(self.bundle / "scripts/install.sh"),
                    "--allow-non-kylin", "--allow-host-arch",
                    "--host-node-bin", str(self.node_bin),
                    "--root", str(root), "--public-url", f"http://other-host:{p_listen}",
                    "--listen-port", str(p_listen), "--pypi-port", str(p_pypi), "--npm-port", str(p_npm),
                    "--nginx-binary", str(self.nginx),
                ],
                capture_output=True, text=True, check=False,
            )
            self.assertNotEqual(conflict.returncode, 0)

            # 5. Boot the installed instance via bin/mirrorctl, import minimal batch, and verify portal + repos!
            nginx_cfg = root / "config/nginx.conf"
            nginx_cfg.write_text(nginx_cfg.read_text(encoding="utf-8").replace(
                f"listen {p_listen};", f"listen 127.0.0.1:{p_listen};"
            ), encoding="utf-8")
            try:
                start = subprocess.run([str(root / "bin/mirrorctl"), "start", "--root", str(root),
                                        "--mode", "background"], capture_output=True, text=True, check=False)
                self.assertEqual(start.returncode, 0, start.stderr + start.stdout)
                imp = subprocess.run([str(root / "bin/mirrorctl"), "import", "--root", str(root),
                                      str(self.minimal_batch)], capture_output=True, text=True, check=False)
                self.assertEqual(imp.returncode, 0, imp.stderr + imp.stdout)
                reb = subprocess.run([str(root / "bin/mirrorctl"), "rebuild-index", "--root", str(root)],
                                     capture_output=True, text=True, check=False)
                self.assertEqual(reb.returncode, 0, reb.stderr + reb.stdout)
                hlth = subprocess.run([str(root / "bin/mirrorctl"), "health", "--root", str(root)],
                                      capture_output=True, text=True, check=False)
                self.assertEqual(hlth.returncode, 0, hlth.stderr + hlth.stdout)
                self.assertEqual(request(p_listen, "/")[0], 200)
                inv = json.loads(request(p_listen, "/inventory.json")[2])
                self.assertEqual(inv["repositories"]["python"]["counts"], {"projects": 3, "versions": 3, "files": 3})
                self.assertEqual(inv["repositories"]["npm"]["counts"], {"projects": 3, "versions": 4, "files": 4})
                verify = subprocess.run(
                    ["bash", str(root / "app/scripts/verify_deployment.sh"), "--root", str(root), "--smoke-client"],
                    capture_output=True, text=True, check=False,
                )
                self.assertEqual(verify.returncode, 0, verify.stderr + verify.stdout)
                self.assertIn("Deployment verification completed successfully", verify.stdout)
            finally:
                subprocess.run([str(root / "bin/mirrorctl"), "stop", "--root", str(root), "--mode", "background"],
                               capture_output=True, text=True, check=False)
