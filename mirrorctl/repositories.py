"""Access the two offline backends through explicitly local connections."""

from base64 import b64encode
from contextlib import contextmanager
import hashlib
from html.parser import HTMLParser
from http.client import HTTPConnection, HTTPException
import json
import os
from pathlib import Path
import stat
from urllib.parse import quote, unquote, urlsplit

from .instance import CREDENTIAL_FILE, IMPORT_USER, _read_password
from .state import managed_directory, regular_file


class RepositoryError(ValueError):
    """A repository did not return the requested metadata or bytes."""


JSON_LIMIT = 32 * 1024**2
PUBLISH_LIMIT = 128 * 1024**2


@contextmanager
def local_response(port: int, path: str, *, method: str = "GET", body=None, headers=None, verify_peer=None):
    connection = HTTPConnection("127.0.0.1", port, timeout=30)
    try:
        if verify_peer is not None:
            connection.connect()
            verify_peer()
        connection.request(method, path, body=body, headers=headers or {})
        yield connection.getresponse()
    except (OSError, HTTPException) as error:
        raise RepositoryError(f"{method} {path}: loopback request failed ({type(error).__name__})") from error
    finally:
        connection.close()


def _check_status(response, path: str, expected=(200,)) -> None:
    if response.status not in expected:
        raise RepositoryError(f"{path}: unexpected HTTP status {response.status}")


def _limited_body(response, path: str) -> bytes:
    data = response.read(JSON_LIMIT + 1)
    if len(data) > JSON_LIMIT:
        raise RepositoryError(f"{path}: metadata response exceeds {JSON_LIMIT} bytes")
    return data


def _http_digests(port, path, expected_size, *, sha512=False):
    sha256 = hashlib.sha256()
    strong = hashlib.sha512() if sha512 else None
    with local_response(port, path) as response:
        _check_status(response, path)
        remaining = expected_size
        while chunk := response.read(min(1024**2, remaining + 1)):
            remaining -= len(chunk)
            if remaining < 0:
                raise RepositoryError(f"{path}: served file exceeds expected size")
            sha256.update(chunk)
            if strong is not None:
                strong.update(chunk)
        if remaining:
            raise RepositoryError(f"{path}: served file is shorter than expected")
    integrity = "sha512-" + b64encode(strong.digest()).decode("ascii") if strong is not None else None
    return sha256.hexdigest(), integrity


class _SimpleLinks(HTMLParser):
    def __init__(self):
        super().__init__()
        self.links = []

    def handle_starttag(self, tag, attrs):
        if tag == "a":
            self.links.extend(value for key, value in attrs if key == "href" and value)


def verify_wheel(config, artifact):
    project_path = f"{config.pypi_prefix}/simple/{quote(artifact.name, safe='')}/"
    local_path = f"{config.pypi_prefix}/packages/{quote(artifact.path.name, safe='')}"
    with local_response(config.pypi_port, project_path) as response:
        _check_status(response, project_path)
        parser = _SimpleLinks()
        parser.feed(_limited_body(response, project_path).decode("utf-8", errors="replace"))
    for link in parser.links:
        parsed = urlsplit(link)
        if unquote(parsed.path) == unquote(local_path) and parsed.fragment == f"sha256={artifact.sha256}":
            break
    else:
        raise RepositoryError(f"{artifact.path.name}: PyPI Simple index lacks its expected SHA256 link")
    actual, _ = _http_digests(config.pypi_port, local_path, artifact.path.stat().st_size)
    if actual != artifact.sha256:
        raise RepositoryError(f"{artifact.path.name}: PyPI served bytes differ from the manifest SHA256")


def npm_package_path(name: str) -> str:
    return "/" + quote(name, safe="@").replace("%2F", "%2f")


def require_npm_registry_version(name: str, version: str) -> None:
    """Apply Verdaccio's node-semver limits to a version already parsed as SemVer."""
    if len(version) > 256:
        raise RepositoryError(f"{name}@{version}: Verdaccio limits npm versions to 256 characters")
    core = version.partition("+")[0].partition("-")[0]
    if any(int(part) > 2**53 - 1 for part in core.split(".")):
        raise RepositoryError(
            f"{name}@{version}: Verdaccio requires major, minor and patch to fit JavaScript safe integers"
        )


def npm_attachment(name: str, version: str) -> str:
    # Verdaccio's filename validator permits @ but rejects SemVer's + separator.
    return f"{name.rsplit('/', 1)[-1]}-{version.replace('+', '@')}.tgz"


def npm_tarball_path(name: str, filename: str) -> str:
    package = "/".join(quote(part, safe="@") for part in name.split("/"))
    return f"/{package}/-/{quote(filename, safe='@')}"


def npm_packument(config, name: str) -> tuple[dict, str | None]:
    path = npm_package_path(name)
    with local_response(config.npm_port, path) as response:
        if response.status == 404:
            return {}, None
        _check_status(response, path)
        try:
            data = json.loads(_limited_body(response, path))
            versions, tags = data["versions"], data["dist-tags"]
            if not isinstance(versions, dict) or not isinstance(tags, dict):
                raise TypeError
            if not all(isinstance(value, dict) for value in versions.values()):
                raise TypeError
            latest = tags.get("latest")
            if latest is not None and (not isinstance(latest, str) or latest not in versions):
                raise ValueError
        except (KeyError, TypeError, ValueError) as error:
            raise RepositoryError(f"{name}: invalid loopback npm package metadata") from error
    return versions, latest


def npm_credentials(config) -> dict[str, str]:
    root = Path(config.root)
    private = managed_directory(root / "private", private=True)
    credential = private / Path(CREDENTIAL_FILE).name
    if not regular_file(credential):
        raise RepositoryError("npm import credentials are missing; initialize the instance")
    info = credential.lstat()
    if info.st_uid != os.geteuid() or stat.S_IMODE(info.st_mode) != 0o600 or info.st_nlink != 1:
        raise RepositoryError("npm import credentials must be owner-only (0600)")
    password = _read_password(credential)
    token = b64encode(f"{IMPORT_USER}:{password}".encode()).decode("ascii")
    return {"Authorization": "Basic " + token, "Content-Type": "application/json"}


def npm_registered_filename(name: str, version: str, dist: dict) -> str:
    from .batch import npm_filename

    url = dist.get("tarball")
    if not isinstance(url, str):
        raise RepositoryError(f"{name}@{version}: missing npm tarball metadata")
    filename = unquote(urlsplit(url).path).rsplit("/", 1)[-1]
    if filename not in {npm_filename(name, version), npm_attachment(name, version)}:
        raise RepositoryError(f"{name}@{version}: unexpected npm attachment filename")
    return filename


def verify_npm(config, artifact, dist: dict) -> None:
    filename = npm_registered_filename(artifact.name, artifact.version, dist)
    path = npm_tarball_path(artifact.name, filename)
    digests = _http_digests(config.npm_port, path, artifact.path.stat().st_size, sha512=True)
    if digests != (artifact.sha256, artifact.integrity):
        raise RepositoryError(f"{artifact.name}@{artifact.version}: npm served bytes differ from the manifest")


def npm_payload(config, artifact, latest, *, publish=False) -> bytes:
    name, version = artifact.name, artifact.version
    filename = npm_attachment(name, version)
    with artifact.path.open("rb") as source:
        sha1 = hashlib.file_digest(source, "sha1").hexdigest()
    data = b64encode(artifact.path.read_bytes()).decode("ascii") if publish else ""
    body = {
        "_id": name,
        "name": name,
        "dist-tags": {"latest": latest},
        "versions": {version: {**artifact.metadata, "dist": {
            "tarball": config.public_url + config.npm_prefix + npm_tarball_path(name, filename),
            "shasum": sha1,
            "integrity": artifact.integrity,
        }}},
        "_attachments": {filename: {
            "content_type": "application/octet-stream", "data": data,
            "length": artifact.path.stat().st_size,
        }},
    }
    encoded = json.dumps(body, ensure_ascii=True, allow_nan=False, separators=(",", ":")).encode()
    attachment_size = 4 * ((artifact.path.stat().st_size + 2) // 3)
    if len(encoded) + (0 if publish else attachment_size) > PUBLISH_LIMIT:
        raise RepositoryError(f"{name}@{version}: npm publish body exceeds Verdaccio's 128 MiB limit")
    return encoded


def publish_npm(config, artifact, latest, headers):
    from .services import verify_npm_listener

    path = npm_package_path(artifact.name)
    body = npm_payload(config, artifact, latest, publish=True)
    with local_response(config.npm_port, path, method="PUT", body=body, headers=headers,
                        verify_peer=lambda: verify_npm_listener(config)) as response:
        _check_status(response, path, (200, 201))


def set_latest(config, name, latest, headers):
    from .services import verify_npm_listener

    path = f"/-/package{npm_package_path(name)}/dist-tags/latest"
    with local_response(config.npm_port, path, method="PUT", body=json.dumps(latest),
                        headers=headers, verify_peer=lambda: verify_npm_listener(config)) as response:
        _check_status(response, path, (200, 201, 204))
