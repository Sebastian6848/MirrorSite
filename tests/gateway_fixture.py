"""Run the rendered units' commands with local tools, socket observers and a loopback listener.

Set MIRRORSITE_NGINX, MIRRORSITE_NODE, MIRRORSITE_NPM_CLI, MIRRORSITE_VERDACCIO
and MIRRORSITE_WHEELHOUSE to override PATH / sibling PoC assets. npm and Verdaccio
must point to the JS entry points, the wheelhouse must include pip and pypiserver.
"""

from base64 import b64encode, urlsafe_b64encode
from contextlib import ExitStack, suppress
import hashlib
from http.client import HTTPConnection
import io
import json
import os
from pathlib import Path
import shlex
import shutil
import signal
import socket
import subprocess
import sys
import tarfile
from tempfile import TemporaryDirectory
import time
from zipfile import ZipFile


PROJECT = Path(__file__).resolve().parents[1]
DIST = PROJECT.parent / "Mirror-PoC/dist"
NODE = DIST / ".build-tools/node"


def runtime(key, default, command=None):
    variable = "MIRRORSITE_" + key
    path = os.environ.get(variable, default)
    if not os.environ.get(variable) and command and (not path or not Path(path).exists()):
        path = shutil.which(command)
    if not path or not Path(path).exists():
        raise RuntimeError(f"Missing gateway test runtime. Set {variable} to the path of {command or default}")
    return Path(path).resolve()


def request(port, path, method="GET", body=None, **headers):
    """A single hop. Never follow an upstream redirect or inherit a proxy."""
    conn = HTTPConnection("127.0.0.1", port, timeout=5)
    headers.setdefault("Host", f"localhost:{port}")
    try:
        conn.request(method, path, body=body, headers=headers)
        response = conn.getresponse()
        return response.status, response.headers, response.read()
    finally:
        conn.close()


def make_wheel(directory, module, source, dependency=""):
    name = module.replace("_", "-")
    info = f"{module}-1.0.0.dist-info"
    metadata = f"Metadata-Version: 2.1\nName: {name}\nVersion: 1.0.0\n"
    if dependency:
        metadata += f"Requires-Dist: {dependency} == 1.0.0\n"
    files = {
        module + ".py": source,
        info + "/METADATA": metadata + "\n",
        info + "/WHEEL": "Wheel-Version: 1.0\nRoot-Is-Purelib: true\nTag: py3-none-any\n",
    }
    with ZipFile(directory / f"{module}-1.0.0-py3-none-any.whl", "w") as wheel:
        records = []
        for path, contents in files.items():
            data = contents.encode()
            wheel.writestr(path, data)
            digest = urlsafe_b64encode(hashlib.sha256(data).digest()).rstrip(b"=").decode()
            records.append(f"{path},sha256={digest},{len(data)}\n")
        wheel.writestr(info + "/RECORD", "".join(records) + f"{info}/RECORD,,\n")


def npm_publish_body(name, source, dependency=None):
    manifest = {"name": name, "version": "1.0.0"}
    if dependency:
        manifest["dependencies"] = {dependency: "1.0.0"}
    buffer = io.BytesIO()
    with tarfile.open(mode="w:gz", fileobj=buffer) as archive:
        for path, contents in [("package.json", json.dumps(manifest)), ("index.js", source)]:
            entry = tarfile.TarInfo("package/" + path)
            data = contents.encode()
            entry.size = len(data)
            archive.addfile(entry, io.BytesIO(data))
    tarball = buffer.getvalue()
    filename = name.split("/")[-1] + "-1.0.0.tgz"
    manifest["dist"] = {
        "tarball": f"http://localhost/{name}/-/{filename}",
        "shasum": hashlib.sha1(tarball).hexdigest(),
        "integrity": "sha512-" + b64encode(hashlib.sha512(tarball).digest()).decode(),
    }
    return json.dumps({
        "_id": name, "name": name, "dist-tags": {"latest": "1.0.0"},
        "versions": {"1.0.0": manifest},
        "_attachments": {filename: {
            "content_type": "application/octet-stream", "length": len(tarball),
            "data": b64encode(tarball).decode(),
        }},
    }).encode()


def stop(process):
    # Each test service has its own session. A worker can outlive the leader.
    with suppress(ProcessLookupError):
        os.killpg(process.pid, signal.SIGTERM)
    with suppress(subprocess.TimeoutExpired):
        process.wait(timeout=5)
    with suppress(ProcessLookupError):
        os.killpg(process.pid, signal.SIGKILL)
    process.wait()


class Gateway:
    def __init__(self, stack: ExitStack):
        self.stack = stack
        nginx = runtime("NGINX", None, "nginx")
        self.node = runtime("NODE", NODE / "bin/node", "node")
        self.npm = runtime("NPM_CLI", NODE / "lib/node_modules/npm/bin/npm-cli.js", "npm")
        verdaccio = runtime("VERDACCIO", DIST / ".local-test/app/node_modules/verdaccio/bin/verdaccio", "verdaccio")
        wheels = runtime("WHEELHOUSE", DIST / "mirror-bootstrap-v1/pypiserver/wheelhouse")
        self.work = Path(stack.enter_context(TemporaryDirectory(prefix="gateway-")))
        if os.geteuid() == 0:
            self.work.chmod(0o711)  # Permit the dropped Nginx worker to traverse.
        self.root = self.work / "site"
        self.env = {
            "HOME": str(self.work), "PATH": os.environ["PATH"], "LANG": "C.UTF-8",
            "PIP_CONFIG_FILE": os.devnull, "PIP_DISABLE_PIP_VERSION_CHECK": "1",
            "NPM_CONFIG_GLOBALCONFIG": os.devnull, "NPM_CONFIG_UPDATE_NOTIFIER": "false",
        }
        self.python = self.work / "venv/bin/python"
        self.install_server(wheels)
        # Hold each reservation until its daemon is ready to bind.
        sockets = [stack.enter_context(socket.socket()) for _ in range(3)]
        for sock in sockets:
            sock.bind(("127.0.0.1", 0))
        self.port, self.pypi_port, self.npm_port = [sock.getsockname()[1] for sock in sockets]
        self.origin = f"http://localhost:{self.port}"
        self.initialize(nginx)
        self.prepare_observers()
        self.start_services(sockets, verdaccio)
        self.publish_packages()

    def install_server(self, wheels):
        self.run(sys.executable, "-m", "venv", "--without-pip", self.python.parents[1])
        pip = next(wheels.glob("pip-*.whl"), None)
        if not pip:
            raise RuntimeError("MIRRORSITE_WHEELHOUSE must include a pip wheel")
        self.run(self.python, "-m", "pip", "install", "--no-index", "--ignore-installed",
                 "--find-links", wheels, "pypiserver==2.4.2", env={"PYTHONPATH": str(pip)})

    def initialize(self, nginx):
        config = self.work / "mirror.json"
        config.write_text(json.dumps({
            "site_name": "Test", "root": str(self.root), "public_url": self.origin,
            "nginx_binary": str(nginx), "pypi_port": self.pypi_port, "npm_port": self.npm_port,
        }))
        self.run(sys.executable, "-m", "mirrorctl", "init", "--config", config, cwd=PROJECT)
        credentials = json.loads((self.root / "private/npm-import.json").read_text())
        pair = f"mirror-import:{credentials['password']}".encode()
        self.auth = {"Authorization": "Basic " + b64encode(pair).decode()}
        self.access = self.root / "nginx/logs/access.log"

        self.stack.callback(self.check_logs)
        packages = self.root / "python/packages"
        make_wheel(packages, "mirror_dep", "value = 41\n")
        make_wheel(packages, "mirror_demo", "import mirror_dep\nvalue = mirror_dep.value + 1\n", "mirror-dep")

    def start_services(self, sockets, verdaccio):
        nginx_config = self.root / "config/nginx.conf"
        listen = f"listen {self.port};"
        rendered = nginx_config.read_text()
        if rendered.count(listen) != 1:
            raise AssertionError("Cannot constrain the gateway listener to loopback")
        nginx_config.write_text(rendered.replace(listen, f"listen 127.0.0.1:{self.port};"))

        pypi = self.directive("pypi", "ExecStart")
        pypi[0] = self.python.with_name("pypi-server")
        self.start("pypi", pypi, sockets[1], "/pypi/simple/", {"PYTHONPATH": str(self.work)})
        npm = self.directive("npm", "ExecStart")
        npm[:2] = [self.node, "--require", self.work / "observe.cjs", verdaccio]
        npm_env = dict(item.split("=", 1) for item in self.directive("npm", "Environment"))
        self.start("npm", npm, sockets[2], "/-/ping", npm_env)
        helper = self.root / "app/mirrorctl/readiness.py"
        helper.parent.mkdir(parents=True)
        shutil.copyfile(PROJECT / "mirrorctl/readiness.py", helper)
        interpreter = self.root / "python/venv/bin/python"
        interpreter.parent.mkdir(parents=True)
        interpreter.symlink_to(self.python)
        self.run(*self.directive("nginx", "ExecStartPre", index=0), cwd=self.root / "nginx")
        self.run(*self.directive("nginx", "ExecStartPre", index=-1), cwd=self.root / "nginx")
        self.start("nginx", self.directive("nginx", "ExecStart"), sockets[0], "/")

    def publish_packages(self):
        for name, source, dependency in [
            ("mirror-leaf", "module.exports = 40;", None),
            ("mirror-main", "module.exports = require('mirror-leaf') + 1;", "mirror-leaf"),
            ("@mirror/demo", "module.exports = require('mirror-main') + 1;", "mirror-main"),
        ]:
            status, _, _ = request(
                self.npm_port, "/" + name.replace("/", "%2f"), "PUT",
                npm_publish_body(name, source, dependency), **self.auth, **{"Content-Type": "application/json"},
            )
            if status != 201:
                raise AssertionError(f"Local mirror-import publish of {name} returned {status}")

    def run(self, *args, cwd=None, env=None):
        result = subprocess.run(args, cwd=cwd or self.work, env={**self.env, **(env or {})},
                                capture_output=True, text=True, timeout=60)
        if result.returncode:
            raise AssertionError(f"{args[0]} failed ({result.returncode})\n{result.stdout}\n{result.stderr}")
        return result.stdout

    def directive(self, service, key, index=None):
        unit = self.root / f"deploy/systemd/mirror-site-{service}.service"
        values = [line.split("=", 1)[1] for line in unit.read_text().splitlines()
                  if line.startswith(key + "=")]
        if index is None:
            value, = values
        else:
            value = values[index]
        return shlex.split(value)

    def start(self, name, args, reservation, path, env=None):
        log = self.work / (name + ".log")
        port = reservation.getsockname()[1]
        reservation.close()
        with log.open("wb") as output:
            process = subprocess.Popen(args, cwd=self.root, env={**self.env, **(env or {})},
                                       stdout=output, stderr=subprocess.STDOUT, start_new_session=True)
        self.stack.callback(stop, process)
        deadline = time.monotonic() + 20
        while process.poll() is None and time.monotonic() < deadline:
            try:
                if request(port, path)[0] == 200:
                    return
            except OSError:
                pass
            time.sleep(0.05)
        raise AssertionError(f"{name} failed readiness check on {path}\n{log.read_text()[-2000:]}")

    def check_logs(self):
        # Called by ExitStack after the daemons flush their output and before cleanup.
        password = json.loads((self.root / "private/npm-import.json").read_text())["password"]
        hashed = (self.root / "npm/htpasswd").read_text().strip().split(":")[1]
        secrets = [password, hashed, self.auth["Authorization"].split()[1]]
        for path in (*self.work.glob("*.log"), *(self.root / "nginx/logs").glob("*.log")):
            contents = path.read_bytes()
            if any(secret.encode() in contents for secret in secrets):
                raise AssertionError(f"Import credentials exposed in {path.name}")
        if (self.root / "outbound").exists():
            raise AssertionError("A repository backend attempted an outbound connection")

    def prepare_observers(self):
        # Observe actual outbound socket attempts, even when DNS/network access fails.
        # The raw Node request URL also distinguishes query forwarding from a registry
        # returning an identical packument after a lossy proxy rewrite.
        (self.work / "sitecustomize.py").write_text("""
import sys
def observe(event, args):
    if event in ('socket.connect', 'socket.getaddrinfo'):
        with open('outbound', 'a') as log:
            print(event, file=log)
sys.addaudithook(observe)
open('pypi-observed', 'w').close()
""")
        (self.work / "observe.cjs").write_text("""
const { subscribe } = require('node:diagnostics_channel');
const { appendFileSync } = require('node:fs');
subscribe('net.client.socket', () => appendFileSync('outbound', 'net.client.socket\\n'));
subscribe('http.server.request.start', ({ request }) => {
  appendFileSync('requests', request.url + '\\n');
});
""")
