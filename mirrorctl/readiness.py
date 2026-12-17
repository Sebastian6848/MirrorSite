"""Probe MirrorSite HTTP endpoints and gate systemd gateway startup."""

from dataclasses import dataclass
from http.client import HTTPConnection, HTTPException
import sys
import time


LOOPBACK = "127.0.0.1"
START_TIMEOUT = 20


@dataclass(frozen=True)
class Probe:
    host: str
    port: int
    path: str
    authority: str | None = None
    method: str = "GET"
    expected: int = 200


def backend_probes(pypi_port: int, pypi_prefix: str, npm_port: int) -> tuple[Probe, Probe]:
    return (
        Probe(LOOPBACK, pypi_port, f"{pypi_prefix}/simple/"),
        Probe(LOOPBACK, npm_port, "/-/ping"),
    )


def probe(target: Probe) -> dict:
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


def wait_for_backends(targets: tuple[Probe, Probe]) -> bool:
    deadline = time.monotonic() + START_TIMEOUT
    while True:
        results = [probe(target) for target in targets]
        if all(result["ok"] for result in results):
            return True
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        time.sleep(min(0.1, remaining))

    print("MirrorSite gateway startup timed out waiting for backend HTTP 200", file=sys.stderr)
    for target, result in zip(targets, results):
        if not result["ok"]:
            status = result["status"]
            detail = f"HTTP {status}" if status is not None else result["error"]
            print(f"{target.host}:{target.port}{target.path}: {detail}", file=sys.stderr)
    return False


if __name__ == "__main__":
    pypi_port, pypi_prefix, npm_port = sys.argv[1:]
    targets = backend_probes(int(pypi_port), pypi_prefix, int(npm_port))
    sys.exit(0 if wait_for_backends(targets) else 1)
