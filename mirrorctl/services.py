"""Control the isolated MirrorSite services and probe their loopback HTTP endpoints."""

from contextlib import contextmanager, suppress
from dataclasses import dataclass
from errno import EINVAL, ENOSYS
from http.client import HTTPConnection, HTTPException
import json
import os
from pathlib import Path
import re
import select
import shlex
import signal
import stat
import subprocess
from tempfile import NamedTemporaryFile
import time
from urllib.parse import urlsplit

from .config import SiteConfig
from .templates import render_templates


class ServiceError(ValueError):
    """A service operation could not be completed safely."""


BACKGROUND_WARNING = (
    "Background services are detached. Ask the administrator to configure systemd "
    "for startup at boot and restart after failure."
)
START_TIMEOUT = 20
STOP_TIMEOUT = 10
LOOPBACK = "127.0.0.1"
UNIT_PROPERTIES = "Id,LoadState,ActiveState,MainPID,FragmentPath,DropInPaths,NeedDaemonReload,UnitFileState"
SERVICE_ORDER = ("pypi", "npm", "nginx")


@dataclass(frozen=True)
class Probe:
    host: str
    port: int
    path: str
    authority: str | None = None
    method: str = "GET"
    expected: int = 200


@dataclass(frozen=True)
class Service:
    name: str
    cwd: Path
    args: tuple[str, ...]
    env: dict[str, str]
    probes: tuple[Probe, ...]
    listeners: frozenset[str]
    preflight: tuple[str, ...] = ()

    @property
    def port(self) -> int:
        return self.probes[0].port

    @property
    def unit(self) -> str:
        return f"mirror-site-{self.name}.service"


def _probes(config: SiteConfig) -> dict[str, Probe]:
    authority = urlsplit(config.public_url).netloc
    host = "::1" if authority.startswith("[") else LOOPBACK
    pypi, npm = f"{config.pypi_prefix}/simple/", f"{config.npm_prefix}/-/ping"
    return {
        "pypi": Probe(LOOPBACK, config.pypi_port, pypi),
        "npm": Probe(LOOPBACK, config.npm_port, "/-/ping"),
        "gateway": Probe(host, config.listen_port, "/", authority),
        "gateway_pypi": Probe(host, config.listen_port, pypi, authority),
        "gateway_npm": Probe(host, config.listen_port, npm, authority),
    }


def _probe(target: Probe) -> dict:
    # Bypass name resolution of the configured origin, proxy settings and redirects.
    conn = HTTPConnection(target.host, target.port, timeout=1)
    headers = {"Host": target.authority} if target.authority else {}
    result = {"ok": False, "status": None, "expected": target.expected, "path": target.path}
    try:
        conn.request(target.method, target.path, headers=headers)
        response = conn.getresponse()
        result.update(ok=response.status == target.expected, status=response.status)
    except (OSError, HTTPException) as error:
        result["error"] = str(error)
    finally:
        conn.close()
    return result


def health(config: SiteConfig) -> dict:
    """Check both private backends, public routes and rejection of write methods."""
    targets = _probes(config)
    checks = {name: _probe(target) for name, target in targets.items()}
    writes = {
        f"{method} {target.path}": _probe(
            Probe(target.host, target.port, target.path, target.authority, method, 405)
        )
        for name, target in targets.items() if name.startswith("gateway")
        for method in ("POST", "PUT", "DELETE", "PATCH")
    }
    checks["gateway_read_only"] = {"ok": all(check["ok"] for check in writes.values()),
                                   "requests": writes}
    return {"ok": all(check["ok"] for check in checks.values()), "checks": checks}


def _services(config: SiteConfig, templates: dict[str, str]) -> tuple[Service, ...]:
    root = Path(config.root)
    targets = _probes(config)
    services = []
    for name in SERVICE_ORDER:
        fields = dict(
            line.split("=", 1)
            for line in templates[f"deploy/systemd/mirror-site-{name}.service"].splitlines()
            if "=" in line
        )
        args = shlex.split(fields["ExecStart"])
        if name == "pypi":
            # A venv created in a path with spaces may use a shell wrapper for its entry point.
            args[:1] = [str(root / "python/venv/bin/python"), "-m", "pypiserver"]
        env = dict(item.split("=", 1) for item in shlex.split(fields.get("Environment", "")))
        if name == "nginx":
            probes = tuple(probe for key, probe in targets.items() if key.startswith("gateway"))
            ipv6 = {"0" * 32, "0" * 24 + "01000000"}
            listeners = ipv6 if probes[0].host == "::1" else {"00000000", "0100007F"}
        else:
            probes = (targets[name],)
            listeners = {"0100007F"}
        services.append(Service(
            name, Path(fields["WorkingDirectory"]), tuple(args), env, probes, frozenset(listeners),
            tuple(shlex.split(fields.get("ExecStartPre", ""))),
        ))
    return tuple(services)


def _state(state: str, **details) -> dict:
    return {"state": state, **details}


def _report(mode: str, states: dict, desired: str = "running") -> dict:
    result = {"ok": all(state["state"] == desired for state in states.values()),
              "mode": mode, "services": states}
    if mode == "background":
        result["warning"] = BACKGROUND_WARNING
    return result


def _private(config: SiteConfig) -> Path:
    root = Path(config.root)
    private = root / "private"
    try:
        info = private.lstat()
    except FileNotFoundError as error:
        raise ServiceError(f"{root}: initialize the instance before managing its services") from error
    if (
        private.resolve() != private or not stat.S_ISDIR(info.st_mode)
        or stat.S_IMODE(info.st_mode) != 0o700 or info.st_uid != os.geteuid()
    ):
        raise ServiceError(f"{private}: expected a private directory owned by this operator (0700)")
    return private


def _record_path(private: Path, service: Service) -> Path:
    return private / f"{service.name}.pid.json"


def _record(private: Path, service: Service) -> dict | None:
    path = _record_path(private, service)
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        return None
    with os.fdopen(fd, "rb") as handle:
        info = os.fstat(handle.fileno())
        if (
            not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid()
            or stat.S_IMODE(info.st_mode) != 0o600 or info.st_nlink != 1
        ):
            raise ServiceError("process identity record must be an owner-only regular file (0600)")
        data = json.loads(handle.read(4096))
    if (
        not isinstance(data, dict) or type(data.get("pid")) is not int or data["pid"] <= 1
        or type(data.get("start_time")) is not int or data["start_time"] < 0
        or not isinstance(data.get("boot_id"), str)
        or not isinstance(data.get("executable"), list) or len(data["executable"]) != 2
        or any(type(value) is not int for value in data["executable"])
        or not isinstance(data.get("launch_fd"), list) or len(data["launch_fd"]) != 3
        or any(type(value) is not int for value in data["launch_fd"]) or data["launch_fd"][0] < 3
    ):
        raise ServiceError("invalid process identity record")
    return data


def _boot_id() -> str:
    return Path("/proc/sys/kernel/random/boot_id").read_text(encoding="ascii").strip()


def _birth(pid: int) -> int:
    fields = Path(f"/proc/{pid}/stat").read_text().rsplit(") ", 1)[1].split()
    if fields[0] in ("Z", "X"):
        raise ProcessLookupError(pid)
    if int(fields[2]) != pid or int(fields[3]) != pid:
        raise ServiceError("process identity has no matching detached session")
    return int(fields[19])


def _process_executable(pid: int) -> list[int]:
    info = Path(f"/proc/{pid}/exe").stat()
    return [info.st_dev, info.st_ino]


def _launch_identity(service: Service, proc: Path, launch_fd: list[int]) -> bool:
    number, device, inode = launch_fd
    path = proc / "fd" / str(number)
    try:
        info = path.stat()
        return (
            [info.st_dev, info.st_ino] == [device, inode]
            and os.readlink(path) == f"/memfd:mirror-site-{service.name} (deleted)"
        )
    except FileNotFoundError:
        return False


def _cmdline_matches(service: Service, cmdline: list[bytes]) -> bool:
    command = [os.fsencode(arg) for arg in service.args]
    # Node and Nginx replace argv after parsing their launch options.
    return (
        cmdline == command
        or (service.name == "npm" and cmdline == [b"verdaccio"])
        or (service.name == "nginx" and cmdline == [b"nginx: master process " + b" ".join(command)])
    )


def _listen_sockets(port: int) -> dict[str, str]:
    listeners = {}
    for table in ("tcp", "tcp6"):
        try:
            lines = Path(f"/proc/net/{table}").read_text(encoding="ascii").splitlines()
        except FileNotFoundError:
            if table == "tcp6":
                continue
            raise
        for line in lines[1:]:
            _, local, _, state, _, _, _, _, _, inode, *_ = line.split()
            address, _, hex_port = local.partition(":")
            if state == "0A" and int(hex_port, 16) == port:
                listeners[inode] = address
    return listeners


def _owns_listener(service: Service, pid: int, sockets: dict[str, str]) -> bool:
    if not sockets or set(sockets.values()) - service.listeners:
        return False
    remaining = set(sockets)
    for fd in Path(f"/proc/{pid}/fd").iterdir():
        with suppress(FileNotFoundError):
            match = re.fullmatch(r"socket:\[(\d+)\]", os.readlink(fd))
            if match:
                remaining.discard(match[1])
    return not remaining


def _pidfd(pid: int) -> int:
    try:
        return os.pidfd_open(pid)
    except (AttributeError, NotImplementedError) as error:
        raise ServiceError("background mode requires Linux pidfd support") from error
    except OSError as error:
        if error.errno in (ENOSYS, EINVAL):  # ENOSYS or EINVAL on a kernel lacking pidfd_open.
            raise ServiceError("background mode requires Linux pidfd support") from error
        raise


def _pid_exited(fd: int, timeout: float = 0) -> bool:
    wait = select.poll()
    wait.register(fd, select.POLLIN)
    return bool(wait.poll(round(timeout * 1000)))


def _verify_pidfds() -> None:
    fd = _pidfd(os.getpid())
    try:
        signal.pidfd_send_signal(fd, 0)
    except (AttributeError, NotImplementedError, OSError) as error:
        raise ServiceError("background mode requires Linux pidfd signaling") from error
    finally:
        os.close(fd)


@contextmanager
def _verified_process(private: Path, service: Service):
    """Yield a pinned process only after checking its recorded identity and sockets."""
    data = _record(private, service)
    if not data or data["boot_id"] != _boot_id():
        yield None
        return
    pid = data["pid"]
    try:
        fd = _pidfd(pid)
    except ProcessLookupError:
        yield None
        return

    try:
        try:
            proc = Path(f"/proc/{pid}")
            command = (proc / "cmdline").read_bytes().rstrip(b"\0").split(b"\0")
            if (
                _birth(pid) != data["start_time"] or proc.stat().st_uid != os.geteuid()
                or os.readlink(proc / "cwd") != str(service.cwd)
                or _process_executable(pid) != data["executable"]
                or not _cmdline_matches(service, command)
                or not _launch_identity(service, proc, data["launch_fd"])
            ):
                raise ServiceError("recorded PID process identity does not match this instance")
            if not _owns_listener(service, pid, _listen_sockets(service.port)):
                raise ServiceError(f"recorded PID does not own the expected listener on {service.port}")
        except (FileNotFoundError, ProcessLookupError):
            if not _pid_exited(fd):
                raise ServiceError("could not verify the recorded PID identity") from None
        yield None if _pid_exited(fd) else (pid, fd)
    finally:
        os.close(fd)


def _background_state(private: Path, service: Service) -> dict:
    try:
        with _verified_process(private, service) as process:
            if process:
                return _state("running", pid=process[0])
        if _listen_sockets(service.port):
            return _state("unmanaged", error=f"port {service.port} is occupied by an unmanaged listener")
    except (ServiceError, ValueError, OSError) as error:
        return _state("unverified", error=str(error))
    return _state("stopped")


def _record_process(private: Path, service: Service, pid: int, identity_fd: int) -> None:
    identity = os.fstat(identity_fd)
    data = {"pid": pid, "boot_id": _boot_id(), "start_time": _birth(pid),
            "executable": _process_executable(pid),
            "launch_fd": [identity_fd, identity.st_dev, identity.st_ino]}
    temp = NamedTemporaryFile(dir=private, prefix=f".{service.name}-", mode="w",
                              encoding="ascii", delete=False)
    try:
        with temp:
            json.dump(data, temp)
            temp.flush()
            os.fsync(temp.fileno())
        os.replace(temp.name, _record_path(private, service))
    finally:
        Path(temp.name).unlink(missing_ok=True)


@contextmanager
def _service_log(private: Path, service: Service):
    path = private / f"{service.name}.log"
    fd = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
    with os.fdopen(fd, "ab") as handle:
        info = os.fstat(handle.fileno())
        if (
            not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid()
            or stat.S_IMODE(info.st_mode) != 0o600 or info.st_nlink != 1
        ):
            raise ServiceError(f"{path}: expected an owner-only regular file (0600)")
        yield handle


def _wait_ready(service: Service, running, owns_port=lambda: True) -> None:
    deadline = time.monotonic() + START_TIMEOUT
    results = []
    while time.monotonic() < deadline:
        if not running():
            raise ServiceError(f"{service.name}: process exited before HTTP readiness")
        if owns_port():
            results = [_probe(target) for target in service.probes]
            if all(result["ok"] for result in results):
                return
        time.sleep(0.1)
    failures = ", ".join(f"{r['path']}: {r['status'] or r.get('error')}" for r in results if not r["ok"])
    raise ServiceError(f"{service.name}: HTTP readiness failed on port {service.port}"
                       + (f" ({failures})" if failures else ""))


def _nginx_workers(pid: int) -> list[int]:
    parent = Path(f"/proc/{pid}")
    children = []
    with suppress(FileNotFoundError):
        children = (parent / f"task/{pid}/children").read_text().split()
    workers = []
    for child in children:
        with suppress(ProcessLookupError, FileNotFoundError):
            fd = _pidfd(int(child))
            try:
                proc = Path("/proc") / child
                fields = (proc / "stat").read_text().rsplit(") ", 1)[1].split()
                title = (proc / "cmdline").read_bytes().split(b"\0", 1)[0]
                if fields[1:4] == [str(pid)] * 3 and title in (
                    b"nginx: worker process", b"nginx: worker process is shutting down",
                    b"nginx: cache manager process", b"nginx: cache loader process",
                ):
                    workers.append(fd)
                    continue
            except OSError:
                pass
            os.close(fd)
    return workers


def _send_signal(fd: int, value: signal.Signals) -> None:
    with suppress(ProcessLookupError):
        signal.pidfd_send_signal(fd, value)


def _terminate(service: Service, pid: int, fd: int) -> None:
    if _pid_exited(fd):
        return
    _send_signal(fd, signal.SIGQUIT if service.name == "nginx" else signal.SIGTERM)
    if _pid_exited(fd, STOP_TIMEOUT):
        return

    workers = _nginx_workers(pid) if service.name == "nginx" else []
    try:
        # The pinned master must still own its PID after inspecting its children.
        if _pid_exited(fd):
            return
        _send_signal(fd, signal.SIGKILL)
        for worker in workers:
            _send_signal(worker, signal.SIGKILL)
        if not all(_pid_exited(handle, STOP_TIMEOUT) for handle in (fd, *workers)):
            raise ServiceError(f"{service.name}: process did not exit after the stop signal")
    finally:
        for worker in workers:
            os.close(worker)


def _start_background(config: SiteConfig, services: tuple[Service, ...]) -> dict:
    private = _private(config)
    _verify_pidfds()
    states = {svc.name: _background_state(private, svc) for svc in services}
    _validate_background_states(states)
    started = []
    try:
        for svc in services:
            if states[svc.name]["state"] == "running":
                _wait_ready(svc, lambda: _background_state(private, svc)["state"] == "running")
                continue
            _record_path(private, svc).unlink(missing_ok=True)
            env = {"PATH": os.defpath, "LANG": "C.UTF-8", "HOME": str(config.root), **svc.env}
            # A daemon keeps this anonymous descriptor across exec, independently of argv.
            # A different process cannot acquire it just by binding the same port and using the same title.
            with (
                os.fdopen(os.memfd_create(f"mirror-site-{svc.name}"), "rb") as identity,
                _service_log(private, svc) as log,
            ):
                if svc.preflight:
                    result = subprocess.run(
                        svc.preflight, cwd=svc.cwd, env=env, stdin=subprocess.DEVNULL,
                        stdout=log, stderr=subprocess.STDOUT, timeout=START_TIMEOUT,
                    )
                    if result.returncode:
                        log_path = private / f"{svc.name}.log"
                        raise ServiceError(f"{svc.name}: configuration test failed; inspect {log_path}")
                process = subprocess.Popen(
                    svc.args, cwd=svc.cwd, env=env, stdin=subprocess.DEVNULL,
                    stdout=log, stderr=subprocess.STDOUT, start_new_session=True,
                    pass_fds=(identity.fileno(),),
                )
                fd = _pidfd(process.pid)
                started.append((svc, process, fd))
                _record_process(private, svc, process.pid, identity.fileno())
            _wait_ready(svc, lambda: process.poll() is None,
                        lambda: _owns_listener(svc, process.pid, _listen_sockets(svc.port)))
            state = _background_state(private, svc)
            if state["state"] != "running":
                raise ServiceError(f"{svc.name}: {state.get('error', 'could not verify the started process')}")
            states[svc.name] = state
    except BaseException as error:
        cleanup_errors = []
        for started_service, process, fd in reversed(started):
            try:
                _terminate(started_service, process.pid, fd)
                process.wait(timeout=STOP_TIMEOUT)
                _record_path(private, started_service).unlink(missing_ok=True)
            except (OSError, ServiceError, subprocess.SubprocessError) as cleanup:
                cleanup_errors.append(str(cleanup))
        if isinstance(error, (OSError, ServiceError, subprocess.SubprocessError)):
            detail = str(error) if isinstance(error, ServiceError) else f"{svc.name}: {error}"
            if cleanup_errors:
                detail += f"; rollback failed: {', '.join(cleanup_errors)}"
            raise ServiceError(detail) from error
        raise
    finally:
        for _, _, fd in started:
            os.close(fd)
    return _report("background", states)


def _validate_background_states(states: dict) -> None:
    for name, state in states.items():
        if state["state"] not in ("stopped", "running"):
            raise ServiceError(f"{name}: {state['error']}")


def _stop_background(config: SiteConfig, services: tuple[Service, ...]) -> dict:
    private = _private(config)
    states = {svc.name: _background_state(private, svc) for svc in services}
    _validate_background_states(states)
    for svc in reversed(services):
        with _verified_process(private, svc) as process:
            if process:
                _terminate(svc, *process)
        _record_path(private, svc).unlink(missing_ok=True)
        if _listen_sockets(svc.port):
            raise ServiceError(f"{svc.name}: port {svc.port} still has a listener after stop")
        states[svc.name] = _state("stopped")
    return _report("background", states, "stopped")


class _SystemdPermissionError(ServiceError):
    pass


def _systemctl(*args: str) -> str:
    try:
        result = subprocess.run(
            ("systemctl", "--system", "--no-pager", "--no-ask-password", *args),
            check=False, stdin=subprocess.DEVNULL, capture_output=True, text=True,
            env={"PATH": os.defpath, "LC_ALL": "C"}, timeout=START_TIMEOUT + STOP_TIMEOUT,
        )
    except (OSError, subprocess.SubprocessError) as error:
        raise ServiceError(f"systemd unavailable: {error}") from error
    if result.returncode:
        message = result.stderr.strip() or f"systemctl returned {result.returncode}"
        if re.search(r"(access denied|permission denied|authentication required)", message, re.IGNORECASE):
            raise _SystemdPermissionError(message)
        raise ServiceError(message)
    return result.stdout


def _systemd_states(services: tuple[Service, ...], templates: dict[str, str]) -> dict:
    states = {}
    for svc in services:
        output = _systemctl("show", f"--property={UNIT_PROPERTIES}", svc.unit)
        fields = dict(line.split("=", 1) for line in output.splitlines() if "=" in line)
        fragment = fields.get("FragmentPath")
        try:
            matches = (
                fields.get("Id") == svc.unit and fields.get("LoadState") == "loaded"
                and fragment and not fields.get("DropInPaths")
                and fields.get("NeedDaemonReload") == "no"
                and Path(fragment).read_text(encoding="utf-8") == templates[f"deploy/systemd/{svc.unit}"]
            )
        except (OSError, UnicodeError):
            matches = False
        if not matches:
            raise ServiceError(f"{svc.unit}: installed definition does not match this instance; "
                               "check the unit file, overrides and daemon reload")
        active = fields.get("ActiveState")
        pid = int(fields.get("MainPID") or 0)
        state = "transitioning"
        if active == "active" and pid > 1:
            state = "running"
        elif active in ("inactive", "failed"):
            state = "stopped"
        states[svc.name] = _state(state, pid=pid or None, unit=svc.unit, active=active,
                                  enabled=fields.get("UnitFileState") == "enabled")
    return states


def _start_systemd(services: tuple[Service, ...], templates: dict[str, str], states: dict) -> dict:
    started = []
    try:
        for svc in services:
            before = states[svc.name]
            if before["state"] != "running":
                if before["state"] == "stopped" and _listen_sockets(svc.port):
                    raise ServiceError(f"{svc.name}: port {svc.port} is occupied by an unmanaged listener")
                started.append(svc)
                _systemctl("start", svc.unit)
            _wait_ready(svc, lambda: _systemd_states((svc,), templates)[svc.name]["state"] == "running")
        return _report("systemd", _systemd_states(services, templates))
    except BaseException as error:
        failures = []
        for svc in reversed(started):
            try:
                if _systemd_states((svc,), templates)[svc.name]["state"] != "stopped":
                    _systemctl("stop", svc.unit)
            except ServiceError as cleanup:
                failures.append(str(cleanup))
        if failures and isinstance(error, ServiceError):
            raise ServiceError(f"{error}; systemd rollback failed: {', '.join(failures)}") from error
        raise


def _stop_systemd(services: tuple[Service, ...], templates: dict[str, str], states: dict) -> dict:
    for svc in reversed(services):
        if states[svc.name]["state"] != "stopped":
            _systemd_states((svc,), templates)
            _systemctl("stop", svc.unit)
            if _systemd_states((svc,), templates)[svc.name]["state"] != "stopped":
                raise ServiceError(f"{svc.unit}: service did not stop")
    return _report("systemd", _systemd_states(services, templates), "stopped")


def _has_background_process(private: Path, services: tuple[Service, ...]) -> bool:
    for svc in services:
        try:
            with _verified_process(private, svc) as process:
                if process:
                    return True
        except (ValueError, OSError):
            # Keep unverified records with their original manager for diagnosis.
            return True
    return False


def _manager(config: SiteConfig, mode: str) -> tuple:
    if mode not in ("auto", "systemd", "background"):
        raise ServiceError(f"unknown service mode: {mode}")
    templates = render_templates(config)
    services = _services(config, templates)
    if mode == "auto":
        private = _private(config)
        # Continue managing an existing fallback after systemd becomes available.
        if _has_background_process(private, services):
            return "background", services, templates, {}
    if mode != "background":
        try:
            return "systemd", services, templates, _systemd_states(services, templates)
        except ServiceError:
            if mode == "systemd":
                raise
    return "background", services, templates, {}


def status(config: SiteConfig, mode: str = "auto") -> dict:
    """Report service ownership and liveness through the selected manager."""
    manager, services, _, states = _manager(config, mode)
    if manager == "background":
        private = _private(config)
        states = {svc.name: _background_state(private, svc) for svc in services}
    return _report(manager, states)


def verify_npm_listener(config: SiteConfig) -> None:
    """Check loopback listener ownership before releasing import credentials."""
    manager, services, _, states = _manager(config, "auto")
    npm = next(service for service in services if service.name == "npm")
    if manager == "background":
        with _verified_process(_private(config), npm) as process:
            if process:
                return
    else:
        state = states["npm"]
        if state["state"] == "running" and _owns_listener(npm, state["pid"], _listen_sockets(npm.port)):
            return
    raise ServiceError("npm import requires the verified listener of this instance; check mirrorctl status")


def start(config: SiteConfig, mode: str = "auto") -> dict:
    """Start and verify the private repositories before starting the gateway."""
    manager, services, templates, states = _manager(config, mode)
    if manager == "systemd":
        try:
            return _start_systemd(services, templates, states)
        except _SystemdPermissionError:
            if mode != "auto" or any(
                state["state"] != "stopped" for state in _systemd_states(services, templates).values()
            ):
                raise
    return _start_background(config, services)


def stop(config: SiteConfig, mode: str = "auto") -> dict:
    """Stop the gateway before either private repository."""
    manager, services, templates, states = _manager(config, mode)
    if manager == "systemd":
        return _stop_systemd(services, templates, states)
    return _stop_background(config, services)


def restart(config: SiteConfig, mode: str = "auto") -> dict:
    """Run the ordered stop followed by the ordered start."""
    stopped = stop(config, mode)
    if not stopped["ok"]:
        raise ServiceError("restart aborted because services did not stop")
    return start(config, "background" if stopped["mode"] == "background" else mode)
