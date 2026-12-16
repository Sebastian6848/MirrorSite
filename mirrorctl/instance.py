"""Initialize an isolated Linux runtime directory without replacing its files."""

from dataclasses import asdict
import fcntl
import hmac
import json
import os
from pathlib import Path
import re
import secrets
import stat
import subprocess
from tempfile import NamedTemporaryFile

from . import PROJECT_ROOT
from .config import SiteConfig, load_config
from .templates import render_templates


class InstanceError(ValueError):
    """The instance cannot safely be initialized with the given settings."""


IMPORT_USER = "mirror-import"
CREDENTIAL_FILE = "private/npm-import.json"
HTPASSWD_FILE = "npm/htpasswd"
INSTANCE_CONFIG = "config/mirror.json"
TEMP_DIRS = {
    f"nginx/temp/{name}": 0o700 for name in ("client_body", "proxy", "fastcgi", "uwsgi", "scgi")
}
DIRECTORIES = {
    "config": 0o750,
    "deploy": 0o750,
    "deploy/systemd": 0o750,
    "web": 0o755,
    "python": 0o750,
    "python/packages": 0o750,
    "runtime": 0o750,
    "npm": 0o750,
    "npm/app": 0o750,
    "npm/storage": 0o750,
    "nginx": 0o751,
    "nginx/logs": 0o751,
    "nginx/temp": 0o751,
    **TEMP_DIRS,
    "private": 0o700,
}
PASSWORD_FORMAT = re.compile(r"[A-Za-z0-9_-]{43}")
APR1_FORMAT = re.compile(r"\$apr1\$([A-Za-z0-9./]{1,8})\$[A-Za-z0-9./]{22}")


def _inspect(path: Path, *, directory: bool = False) -> os.stat_result | None:
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None

    if stat.S_ISLNK(info.st_mode):
        raise InstanceError(f"{path}: symbolic link is not allowed for a managed path")
    if directory:
        if not stat.S_ISDIR(info.st_mode):
            raise InstanceError(f"{path}: expected a directory")
    elif not stat.S_ISREG(info.st_mode):
        raise InstanceError(f"{path}: expected a regular file")
    return info


def _check_managed_file(path: Path) -> os.stat_result | None:
    info = _inspect(path)
    if info is None or info.st_nlink == 1:
        return info

    # A process killed after link() can leave its temporary name in place.
    if info.st_nlink == 2:
        for staged in path.parent.glob(f".mirrorctl-init-{path.name}-*"):
            if os.path.samestat(staged.lstat(), info):
                staged.unlink()
                return path.lstat()
    raise InstanceError(f"{path}: expected a regular file with a single link")


def _check_managed_directory(path: Path, *, worker_owned: bool = False) -> None:
    info = _inspect(path, directory=True)
    if info is None:
        return
    if info.st_mode & 0o022 or (not worker_owned and info.st_uid != os.geteuid()):
        raise InstanceError(f"{path}: managed directory must have a trusted owner and no group/world write access")


def _make_directory(path: Path, mode: int) -> None:
    try:
        path.mkdir(mode=mode)
    except FileExistsError:
        return
    path.chmod(mode)


def _make_root(root: Path) -> None:
    if any(path.is_symlink() for path in (root, *root.parents)) or root.resolve() != root:
        raise InstanceError(f"{root}: instance paths must not traverse a symbolic link")

    poc_source = PROJECT_ROOT.parent / "Mirror-PoC"
    installed_app = root / "app"
    if (
        (PROJECT_ROOT.is_relative_to(root) and PROJECT_ROOT != installed_app)
        or root.is_relative_to(PROJECT_ROOT)
        or root.is_relative_to(poc_source)
    ):
        raise InstanceError(f"{root}: use a runtime directory separate from the source and PoC")

    for parent in reversed((root, *root.parents)):
        if _inspect(parent, directory=True) is None:
            _make_directory(parent, 0o751)
    _check_managed_directory(root)


def _check_worker_paths(root: Path) -> None:
    if os.geteuid() != 0:
        return

    for path in (root, *root.parents, root / "nginx", root / "nginx/logs",
                 root / "nginx/temp", root / "web"):
        info = _inspect(path, directory=True)
        if info is not None and not info.st_mode & stat.S_IXOTH:
            raise InstanceError(f"{path}: the Nginx worker requires directory traversal")
    portal = root / "web/index.html"
    info = _inspect(portal)
    if info is not None and not info.st_mode & stat.S_IROTH:
        raise InstanceError(f"{portal}: the Nginx worker requires read access")


def _write_new(path: Path, contents: bytes, mode: int) -> None:
    # Link a completed file into place atomically, without replacing a destination.
    with NamedTemporaryFile(dir=path.parent, prefix=f".mirrorctl-init-{path.name}-") as temporary:
        temporary.write(contents)
        temporary.flush()
        os.fchmod(temporary.fileno(), mode)
        os.fsync(temporary.fileno())
        os.link(temporary.name, path)
    directory_fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        os.fsync(directory_fd)
    finally:
        os.close(directory_fd)


def _hash_password(password: str, salt: str | None = None) -> str:
    command = ["openssl", "passwd", "-apr1", "-stdin"]
    if salt is not None:
        command.extend(["-salt", salt])
    try:
        result = subprocess.run(
            command, input=password + "\n", capture_output=True,
            text=True, check=True, timeout=10,
        )
    except (OSError, subprocess.SubprocessError):
        raise InstanceError("OpenSSL could not generate the htpasswd hash; check 'openssl passwd -apr1'") from None
    hashed = result.stdout.strip()
    if not APR1_FORMAT.fullmatch(hashed):
        raise InstanceError("OpenSSL returned an unexpected htpasswd hash format")
    return hashed


def _read_password(path: Path) -> str:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        password = data["password"]
        if data["username"] == IMPORT_USER and isinstance(password, str) and PASSWORD_FORMAT.fullmatch(password):
            return password
    except (UnicodeError, ValueError, KeyError, TypeError):
        pass
    raise InstanceError(f"{path}: invalid import credential file")


def _prepare_credentials(root: Path) -> dict[str, bytes]:
    credential_path = root / CREDENTIAL_FILE
    htpasswd_path = root / HTPASSWD_FILE
    for path in (credential_path, htpasswd_path):
        info = _check_managed_file(path)
        if info is not None and (stat.S_IMODE(info.st_mode) != 0o600 or info.st_uid != os.geteuid()):
            raise InstanceError(f"{path}: credential files must be owner-only (0600)")

    if htpasswd_path.exists() and not credential_path.exists():
        raise InstanceError(f"{htpasswd_path}: restore the matching private import credential before initializing")

    pending = {}
    if credential_path.exists():
        password = _read_password(credential_path)
    else:
        password = secrets.token_urlsafe(32)
        contents = json.dumps({"username": IMPORT_USER, "password": password}) + "\n"
        pending[CREDENTIAL_FILE] = contents.encode("utf-8")

    if htpasswd_path.exists():
        try:
            user, _, previous = htpasswd_path.read_text(encoding="ascii").strip().partition(":")
        except UnicodeError:
            raise InstanceError(f"{htpasswd_path}: invalid htpasswd entry") from None
        match = APR1_FORMAT.fullmatch(previous)
        if user != IMPORT_USER or not match:
            raise InstanceError(f"{htpasswd_path}: invalid htpasswd entry")
        if not hmac.compare_digest(previous, _hash_password(password, match[1])):
            raise InstanceError(f"{htpasswd_path}: password hash does not match the private import credential")
    else:
        entry = f"{IMPORT_USER}:{_hash_password(password)}\n"
        pending[HTPASSWD_FILE] = entry.encode("ascii")
    return pending


def _portal_assets(config: SiteConfig) -> dict[str, bytes]:
    web_root = PROJECT_ROOT / "web"
    assets: dict[str, bytes] = {}
    if web_root.exists():
        _inspect(web_root, directory=True)
        for item in sorted(web_root.iterdir()):
            if item.name in ("inventory.json", "site.json") or item.name.startswith("."):
                continue
            if _inspect(item) is not None:
                assets[f"web/{item.name}"] = item.read_bytes()
    site_meta = {
        "site_name": config.site_name,
        "public_url": config.public_url,
        "pypi_prefix": config.pypi_prefix,
        "npm_prefix": config.npm_prefix,
    }
    assets["web/site.json"] = (json.dumps(site_meta, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
    return assets


def _replace_managed_file(path: Path, contents: bytes, mode: int) -> None:
    _check_managed_file(path)
    with NamedTemporaryFile(dir=path.parent, prefix=f".mirrorctl-init-{path.name}-", delete=False) as temporary:
        try:
            temporary.write(contents)
            temporary.flush()
            os.fchmod(temporary.fileno(), mode)
            os.fsync(temporary.fileno())
            os.replace(temporary.name, path)
        finally:
            Path(temporary.name).unlink(missing_ok=True)
    directory_fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        os.fsync(directory_fd)
    finally:
        os.close(directory_fd)


def _populate_instance(root: Path, config: SiteConfig, *, refresh_web: bool = False) -> None:
    configuration = json.dumps(asdict(config), default=str, ensure_ascii=False, indent=2) + "\n"
    text_files = {
        INSTANCE_CONFIG: configuration,
        **render_templates(config),
    }
    contents = {path: text.encode("utf-8") for path, text in text_files.items()}
    portal_assets = _portal_assets(config)
    contents.update(portal_assets)

    for relative in DIRECTORIES:
        _check_managed_directory(root / relative, worker_owned=relative in TEMP_DIRS)
    private_info = _inspect(root / "private", directory=True)
    if private_info is not None and stat.S_IMODE(private_info.st_mode) != 0o700:
        raise InstanceError(f"{root / 'private'}: private directory must use mode 0700")
    existing = {relative for relative in contents if _check_managed_file(root / relative) is not None}
    if INSTANCE_CONFIG in existing and load_config(root / INSTANCE_CONFIG) != config:
        raise InstanceError(f"{root / INSTANCE_CONFIG}: requested settings differ from this instance")
    _check_worker_paths(root)
    pending_credentials = _prepare_credentials(root)

    for relative, mode in DIRECTORIES.items():
        _make_directory(root / relative, mode)
    # Store the recovery source first, so a retry can recreate a missing hash.
    for relative, data in pending_credentials.items():
        _write_new(root / relative, data, 0o600)
    for relative, data in contents.items():
        mode = 0o644 if relative.startswith("web/") else 0o640
        if relative not in existing:
            _write_new(root / relative, data, mode)
        elif refresh_web and relative in portal_assets:
            _replace_managed_file(root / relative, data, mode)


def initialize_instance(config: SiteConfig, *, refresh_web: bool = False) -> None:
    """Create missing runtime assets and confirm the existing import credentials."""
    root = Path(config.root)
    _make_root(root)
    directory_fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        fcntl.flock(directory_fd, fcntl.LOCK_EX)
        _populate_instance(root, config, refresh_web=refresh_web)
    finally:
        os.close(directory_fd)
