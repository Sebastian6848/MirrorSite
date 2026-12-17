"""Render deployment file contents without writing to deployment paths."""

from string import Template
from urllib.parse import urlsplit

from . import PROJECT_ROOT
from .config import SiteConfig


NGINX_UNIT = "deploy/systemd/mirror-site-nginx.service"
TEMPLATE_TARGETS = (
    "config/nginx.conf",
    "config/verdaccio.yaml",
    "deploy/systemd/mirror-site-pypi.service",
    "deploy/systemd/mirror-site-npm.service",
    NGINX_UNIT,
)


def legacy_nginx_unit(current: str) -> str:
    """Derive the stock fragment that preceded the gateway readiness gate."""
    return "".join(
        line for line in current.splitlines(keepends=True)
        if line != "TimeoutStartSec=25\n"
        and not (line.startswith("ExecStartPre=") and '/app/mirrorctl/readiness.py"' in line)
    )


def render_templates(config: SiteConfig) -> dict[str, str]:
    """Return a mapping from relative target paths to rendered file contents."""
    authority = urlsplit(config.public_url).netloc
    listen = f"[::]:{config.listen_port}" if authority.startswith("[") else config.listen_port
    values = {
        "root": config.root,
        "public_url": config.public_url,
        "public_authority": authority,
        "listen": listen,
        "nginx_binary": config.nginx_binary,
        "upstream_host": config.upstream_host,
        "pypi_port": config.pypi_port,
        "pypi_prefix": config.pypi_prefix,
        "npm_port": config.npm_port,
        "npm_prefix": config.npm_prefix,
    }
    return {
        target: Template(
            (PROJECT_ROOT / f"{target}.template").read_text(encoding="utf-8")
        ).substitute(values)
        for target in TEMPLATE_TARGETS
    }
