"""Load and validate the JSON settings shared by all deployment templates."""

from dataclasses import dataclass
from ipaddress import IPv4Address, IPv6Address
import json
from pathlib import Path, PurePosixPath
import re
from urllib.parse import urlsplit


class ConfigError(ValueError):
    """A configuration file could not be read or contains invalid settings."""


@dataclass(frozen=True)
class SiteConfig:
    site_name: str
    public_url: str
    listen_port: int
    root: PurePosixPath
    nginx_binary: PurePosixPath
    upstream_host: str
    pypi_port: int
    pypi_prefix: str
    npm_port: int
    npm_prefix: str


DEFAULTS = {
    "root": "/data/mirror-site",
    "nginx_binary": "/data/nginx/sbin/nginx",
    "upstream_host": "127.0.0.1",
    "pypi_port": 18080,
    "pypi_prefix": "/pypi",
    "npm_port": 14873,
    "npm_prefix": "/npm",
}
REQUIRED = ("site_name", "public_url")
HOST_LABEL = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?")
TEMPLATE_PATH = re.compile(r"/[A-Za-z0-9_./ -]+")


def _public_url(value: object) -> tuple[str, int]:
    message = "public_url must be an HTTP origin with a valid host and optional port"
    if not isinstance(value, str) or re.search(r"[\s\x00-\x1f\x7f?#]", value):
        raise ConfigError(message)

    try:
        url = urlsplit(value)
        host = url.hostname
        port = url.port
        if (
            url.scheme != "http" or not host or url.username is not None
            or url.path not in ("", "/") or url.netloc.endswith(":") or port == 0
        ):
            raise ValueError(message)

        if url.netloc.startswith("["):
            IPv6Address(host)
            if not re.fullmatch(r"\[[0-9A-Fa-f:.]+\](?::[0-9]+)?", url.netloc):
                raise ValueError(message)
        elif re.fullmatch(r"[0-9.]+", host):
            IPv4Address(host)
        elif len(host.rstrip(".")) > 253 or not all(
            HOST_LABEL.fullmatch(label) for label in host.removesuffix(".").split(".")
        ):
            raise ValueError(message)
    except ValueError:
        raise ConfigError(message) from None

    return f"http://{url.netloc}", port if port is not None else 80


def _absolute_path(key: str, value: object) -> PurePosixPath:
    # These paths are interpolated into Nginx, YAML and systemd syntax.
    if (
        not isinstance(value, str) or not TEMPLATE_PATH.fullmatch(value)
        or value.endswith(" ") or value.startswith("//")
        or ".." in PurePosixPath(value).parts or PurePosixPath(value) == PurePosixPath("/")
    ):
        raise ConfigError(f"{key} must be an absolute path using template-safe characters")
    return PurePosixPath(value)


def _port(key: str, value: object) -> int:
    if type(value) is not int or not 1 <= value <= 65535:
        raise ConfigError(f"{key} must be an integer from 1 to 65535")
    return value


def _prefix(key: str, value: object) -> str:
    if not isinstance(value, str) or not re.fullmatch(r"/[a-z][a-z0-9-]*", value):
        raise ConfigError(f"{key} must be a single lowercase URL path segment, such as /pypi")
    return value


def validate_config(data: object) -> SiteConfig:
    """Merge optional defaults and validate the deployment as a whole."""
    if not isinstance(data, dict):
        raise ConfigError("configuration must be a JSON object")

    for key in REQUIRED:
        if key not in data:
            raise ConfigError(f"missing required field: {key}")
    unknown = data.keys() - DEFAULTS.keys() - set(REQUIRED) - {"listen_port"}
    if unknown:
        raise ConfigError(f"unknown configuration fields: {', '.join(sorted(unknown))}")

    values = {**DEFAULTS, **data}
    site_name = values["site_name"]
    if not isinstance(site_name, str) or not site_name.strip():
        raise ConfigError("site_name must be a non-empty string")

    public_url, public_port = _public_url(values["public_url"])
    listen_port = _port("listen_port", values.get("listen_port", public_port))
    if listen_port != public_port:
        raise ConfigError("listen_port must match the port in public_url")
    pypi_port = _port("pypi_port", values["pypi_port"])
    npm_port = _port("npm_port", values["npm_port"])
    if len({listen_port, pypi_port, npm_port}) != 3:
        raise ConfigError("listen_port, pypi_port and npm_port must be distinct")

    root = _absolute_path("root", values["root"])
    for reserved in map(PurePosixPath, ("/data/mirror-poc", "/data/nginx", "/etc/nginx")):
        if root.is_relative_to(reserved) or reserved.is_relative_to(root):
            raise ConfigError(f"root must be independent of {reserved}")

    nginx_binary = _absolute_path("nginx_binary", values["nginx_binary"])
    upstream_host = values["upstream_host"]
    if upstream_host != "127.0.0.1":
        raise ConfigError("upstream_host must be 127.0.0.1")

    pypi_prefix = _prefix("pypi_prefix", values["pypi_prefix"])
    npm_prefix = _prefix("npm_prefix", values["npm_prefix"])
    if pypi_prefix == npm_prefix:
        raise ConfigError("pypi_prefix and npm_prefix must be distinct")

    return SiteConfig(
        site_name, public_url, listen_port, root, nginx_binary, upstream_host,
        pypi_port, pypi_prefix, npm_port, npm_prefix,
    )


def load_config(path: str | Path) -> SiteConfig:
    """Read a UTF-8 JSON file and return validated settings."""
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except (UnicodeError, json.JSONDecodeError) as error:
        raise ConfigError(f"{path}: invalid JSON: {error}") from error
    except OSError as error:
        raise ConfigError(f"{path}: {error.strerror}") from error
    return validate_config(data)
