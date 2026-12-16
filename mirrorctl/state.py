"""Private instance state and durable filesystem writes."""

from contextlib import contextmanager
from datetime import datetime, timezone
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import stat
from tempfile import NamedTemporaryFile


class StateError(ValueError):
    """An operation cannot safely read or update instance state."""


BATCH_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}")


def timestamp() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def managed_directory(path: Path, *, private: bool = False) -> Path:
    if path.resolve(strict=True) != path:
        raise StateError(f"{path}: symbolic links are not allowed in managed directory paths")
    info = path.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o022:
        raise StateError(f"{path}: expected a directory owned by the current user without group/world write")
    if private and stat.S_IMODE(info.st_mode) != 0o700:
        raise StateError(f"{path}: expected owner-only directory (0700)")
    return path


def regular_file(path: Path) -> bool:
    try:
        info = path.lstat()
    except FileNotFoundError:
        return False
    if not stat.S_ISREG(info.st_mode):
        raise StateError(f"{path.name}: expected a regular file")
    return True


@contextmanager
def operation_lock(root: Path, *, shared: bool = False):
    """Use the same instance-directory lock as init without adding a lockfile."""
    managed_directory(root)
    descriptor = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        try:
            access = fcntl.LOCK_SH if shared else fcntl.LOCK_EX
            fcntl.flock(descriptor, access | fcntl.LOCK_NB)
        except BlockingIOError:
            raise StateError("another operation is using this MirrorSite instance") from None
        yield
    finally:
        os.close(descriptor)


@contextmanager
def atomic_file(path: Path, mode: int, *, replace: bool = True):
    """Sync contents and directory, optionally refusing an existing destination."""
    prefix = ".mirrorctl-" if replace else _link_prefix(path)
    with NamedTemporaryFile(dir=path.parent, prefix=prefix, delete=False) as staged:
        try:
            yield staged
            staged.flush()
            os.fchmod(staged.fileno(), mode)
            os.fsync(staged.fileno())
            if replace:
                os.replace(staged.name, path)
            else:
                os.link(staged.name, path)
        finally:
            Path(staged.name).unlink(missing_ok=True)
        _sync_directory(path.parent)


def _link_prefix(path: Path) -> str:
    key = hashlib.sha256(os.fsencode(path.name)).hexdigest()[:20]
    return f".mirrorctl-{key}-"


def check_atomic_link(path: Path, *, recover: bool = False) -> None:
    """Recognize a temporary name left by interruption just after link()."""
    info = path.lstat()
    if info.st_nlink == 1:
        return
    if info.st_nlink == 2:
        for candidate in path.parent.glob(_link_prefix(path) + "*"):
            staged = candidate.lstat()
            if os.path.samestat(info, staged):
                if recover:
                    candidate.unlink()
                    _sync_directory(path.parent)
                return
    raise StateError(f"{path.name}: unexpected hard links in the package store")


def _sync_directory(path: Path) -> None:
    descriptor = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def write_json(path: Path, value, mode: int) -> None:
    with atomic_file(path, mode) as staged:
        staged.write((json.dumps(value, ensure_ascii=True, indent=2) + "\n").encode())


def _history_dir(root: Path, *, create: bool = False) -> Path:
    path = managed_directory(root / "private", private=True) / "imports"
    if create:
        try:
            path.mkdir(mode=0o700)
        except FileExistsError:
            pass
        else:
            _sync_directory(path.parent)
    if path.exists() or path.is_symlink():
        managed_directory(path, private=True)
    return path


def _read_record(path: Path) -> dict | None:
    if not regular_file(path):
        return None
    info = path.lstat()
    if info.st_uid != os.geteuid() or stat.S_IMODE(info.st_mode) != 0o600 or info.st_nlink != 1:
        raise StateError(f"{path.name}: import history must be owner-only (0600)")
    try:
        record = json.loads(path.read_text(encoding="utf-8"))
        if record["batch_id"] != path.stem or not isinstance(record["attempts"], list):
            raise ValueError
        if not record["attempts"] or record["attempts"][-1]["status"] != record["status"]:
            raise ValueError
        # All callers hold the instance lock. An unfinished write attempt in
        # the journal therefore belongs to an import that exited abruptly.
        if record["status"] == "running":
            record["status"] = "partial_failed"
            record["attempts"][-1].update(status="partial_failed", interrupted=True)
        return record
    except (KeyError, TypeError, ValueError):
        raise StateError(f"{path.name}: invalid import history") from None


def read_history(root: Path, batch_id: str | None = None):
    """Read the journal while holding the instance's operation lock."""
    directory = _history_dir(root)
    if batch_id is not None:
        if not BATCH_ID.fullmatch(batch_id):
            raise StateError("invalid batch_id")
        return _read_record(directory / f"{batch_id}.json")

    summaries = []
    for path in sorted(directory.glob("*.json")):
        record = _read_record(path)
        if record is not None:
            summaries.append({
                "batch_id": record["batch_id"],
                "status": record["status"],
                "attempts": len(record["attempts"]),
                "updated_at": record["attempts"][-1]["updated_at"],
                "counts": record["attempts"][-1]["counts"],
            })
    return summaries


def write_history(root: Path, record: dict) -> None:
    directory = _history_dir(root, create=True)
    write_json(directory / f"{record['batch_id']}.json", record, 0o600)
