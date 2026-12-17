"""Preflight, publish and resume an offline increment under the instance lock."""

from collections import Counter
from dataclasses import dataclass
import hashlib
import json
from pathlib import Path
import shutil

from .repositories import (
    JSON_LIMIT, RepositoryError, npm_attachment, npm_credentials, npm_packument,
    npm_payload, publish_npm, require_npm_registry_version, set_latest, verify_npm, verify_wheel,
)
from .state import (
    StateError, atomic_file, check_atomic_link, managed_directory, operation_lock, read_history,
    regular_file, timestamp, write_history,
)


NPM_METADATA_BUDGET = JSON_LIMIT * 3 // 4


@dataclass
class _NpmProject:
    versions: dict
    projected: set
    latest: str | None
    metadata_bytes: int


def _digest(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def _dist(versions: dict, version: str) -> dict:
    dist = versions.get(version, {}).get("dist")
    if not isinstance(dist, dict):
        raise RepositoryError(f"npm version {version}: missing dist metadata")
    return dist


def _wheel_preflight(artifact, packages, wheel_versions, identity) -> str:
    destination = packages / artifact.path.name
    if regular_file(destination):
        check_atomic_link(destination)
        if _digest(destination) != artifact.sha256:
            raise RepositoryError(f"{destination.name}: existing file has a different SHA256")
        return "skip"
    if identity in wheel_versions:
        raise RepositoryError(f"{artifact.name} {artifact.version}: a different wheel already uses this version")
    return "import"


def _npm_preflight(config, artifact, cache) -> tuple[str, str]:
    from .semver import latest_version, semver_key

    name, version = artifact.name, artifact.version
    require_npm_registry_version(name, version)
    storage = managed_directory(Path(config.root) / "npm/storage")
    package_dir = storage / name
    if "/" in name and (package_dir.parent.exists() or package_dir.parent.is_symlink()):
        managed_directory(package_dir.parent)
    package_exists = package_dir.exists() or package_dir.is_symlink()
    if package_exists:
        managed_directory(package_dir)
    if name not in cache:
        existing, current_latest = npm_packument(config, name)
        on_disk = package_dir / "package.json"
        stored_size = on_disk.stat().st_size if regular_file(on_disk) else 0
        wire_size = len(json.dumps(existing, ensure_ascii=True).encode())
        cache[name] = _NpmProject(existing, set(existing), current_latest, max(stored_size, wire_size))
    project = cache[name]

    disposition = "import"
    if version in project.versions:
        dist = _dist(project.versions, version)
        if dist.get("integrity") not in (None, artifact.integrity):
            raise RepositoryError(f"{name}@{version}: existing version has a different SHA512")
        verify_npm(config, artifact, dist)
        disposition = "skip"
    elif package_exists and regular_file(package_dir / npm_attachment(name, version)):
        raise RepositoryError(f"{name}@{version}: unregistered npm attachment; inspect the registry storage before retry")
    latest = latest_version(sorted(project.projected | {version}))
    if project.latest is not None and semver_key(project.latest) == semver_key(latest):
        latest = project.latest
    if latest != version:
        require_npm_registry_version(name, latest)
    if disposition == "import":
        payload = npm_payload(config, artifact, latest)
        # Allow for indentation, generated registry fields, and Verdaccio's
        # package-level readme copy before either 32 MiB reader is reached.
        projected = project.metadata_bytes + 2 * len(payload) + 4096
        if projected > NPM_METADATA_BUDGET:
            raise RepositoryError(f"{name}: projected npm project metadata exceeds the preflight budget")
        project.metadata_bytes = projected
    project.projected.add(version)
    return disposition, latest


def _wheel_versions(packages) -> set:
    try:
        from packaging.utils import InvalidWheelFilename, parse_wheel_filename
    except ImportError:
        raise StateError("wheel operations require packaging from the private venv or offline wheelhouse") from None

    versions = set()
    for path in packages.glob("*.whl"):
        regular_file(path)
        try:
            name, version, _, _ = parse_wheel_filename(path.name)
        except InvalidWheelFilename:
            raise RepositoryError(f"{path.name}: invalid wheel filename in repository") from None
        versions.add((name, version))
    return versions


def _preflight(config, artifacts, items):
    packages = Path(config.root) / "python/packages"
    wheel_versions = set()
    if any(artifact.kind == "python" for artifact in artifacts):
        managed_directory(packages)
        wheel_versions = _wheel_versions(packages)
        from packaging.version import Version
    npm_cache = {}
    npm_latest = {}
    for artifact, item in zip(artifacts, items, strict=True):
        try:
            if artifact.kind == "python":
                identity = artifact.name, Version(artifact.version)
                item["status"] = _wheel_preflight(artifact, packages, wheel_versions, identity)
                wheel_versions.add(identity)
            else:
                item["status"], npm_latest[artifact.name] = _npm_preflight(config, artifact, npm_cache)
        except (OSError, ValueError) as error:
            item.update(status="conflict", error=str(error))
    return npm_cache, npm_latest


def _write_wheel(config, artifact) -> None:
    destination = Path(config.root) / "python/packages" / artifact.path.name
    with atomic_file(destination, 0o644, replace=False) as staged, artifact.path.open("rb") as source:
        shutil.copyfileobj(source, staged, 1024**2)


def _execute(config, artifact, disposition, latest, auth):
    if artifact.kind == "python":
        if disposition == "import":
            _write_wheel(config, artifact)
        else:
            destination = Path(config.root) / "python/packages" / artifact.path.name
            check_atomic_link(destination, recover=True)
        verify_wheel(config, artifact)
        return

    name, version = artifact.name, artifact.version
    versions, current_latest = npm_packument(config, name)
    if disposition == "import":
        if version in versions:
            raise RepositoryError(f"{name}@{version}: version appeared after preflight")
        if latest not in versions and latest != version:
            from .semver import latest_version

            publish_latest = latest_version([*versions, version])
        else:
            publish_latest = latest
        publish_npm(config, artifact, publish_latest, auth)
        versions, current_latest = npm_packument(config, name)
    verify_npm(config, artifact, _dist(versions, version))
    if current_latest != latest and latest in versions:
        set_latest(config, name, latest, auth)
        if npm_packument(config, name)[1] != latest:
            raise RepositoryError(f"{name}: npm did not retain the expected latest version")


def _item(artifact) -> dict:
    return {
        "kind": artifact.kind, "name": artifact.name, "version": artifact.version,
        "filename": artifact.path.name, "sha256": artifact.sha256, "status": "not_attempted",
    }


def _progress(report, status):
    counts = Counter(item["status"] for item in report["items"])
    if status in {"running", "partial_failed", "completed", "already_completed"}:
        for outcome in ("success", "skipped", "failed", "not_attempted"):
            counts.setdefault(outcome, 0)
    report.update(status=status, updated_at=timestamp(), counts=dict(counts))


def _save(root, record, report, status):
    _progress(report, status)
    record["status"] = status
    write_history(root, record)


def import_batch(config, batch, *, dry_run=False) -> tuple[dict, int]:
    root = Path(config.root)
    with operation_lock(root):
        record = read_history(root, batch.batch_id)
        if record is not None:
            if record["manifest_sha256"] != batch.manifest_sha256:
                raise StateError(f"{batch.batch_id}: batch_id already bound to a different manifest")
            previous_archive = record["archive_sha256"]
            if previous_archive and batch.archive_sha256 and previous_archive != batch.archive_sha256:
                raise StateError(f"{batch.batch_id}: batch_id already bound to a different archive")
            if record["status"] == "completed":
                if not dry_run and not previous_archive and batch.archive_sha256:
                    record["archive_sha256"] = batch.archive_sha256
                    write_history(root, record)
                report = {**record["attempts"][-1], "batch_id": batch.batch_id}
                report["items"] = [{**item, "status": "skipped"} for item in report["items"]]
                _progress(report, "already_completed")
                return report, 0

        artifacts = batch.artifacts
        items = [_item(artifact) for artifact in artifacts]
        report = {"batch_id": batch.batch_id, "items": items}
        npm_cache, npm_latest = _preflight(config, artifacts, items)
        if any(item["status"] == "conflict" for item in items):
            if not dry_run:
                for item in items:
                    if item["status"] != "conflict":
                        item["status"] = "not_attempted"
            _progress(report, "rejected")
            return report, 1

        needs_auth = any(
            item["kind"] == "npm"
            and (item["status"] == "import" or npm_cache[item["name"]].latest != npm_latest[item["name"]])
            for item in items
        )
        auth = {}
        if npm_cache:
            from .services import verify_npm_listener

            verify_npm_listener(config)
        if needs_auth:
            auth = npm_credentials(config)
        if dry_run:
            _progress(report, "dry_run")
            return report, 0

        if record is None:
            record = {
                "batch_id": batch.batch_id, "manifest_sha256": batch.manifest_sha256,
                "archive_sha256": batch.archive_sha256, "attempts": [],
            }
        else:
            record["archive_sha256"] = record["archive_sha256"] or batch.archive_sha256

        plan = [item["status"] for item in items]
        for item in items:
            item["status"] = "not_attempted"
        report["started_at"] = timestamp()
        record["attempts"].append(report)
        active_item = None
        try:
            _save(root, record, report, "running")
            for artifact, item, action in zip(artifacts, items, plan, strict=True):
                active_item = item
                _execute(config, artifact, action, npm_latest.get(artifact.name), auth)
                item["status"] = "success" if action == "import" else "skipped"
                active_item = None
                _save(root, record, report, "running")
            _save(root, record, report, "completed")
        except (OSError, ValueError, KeyboardInterrupt) as error:
            interrupted = isinstance(error, KeyboardInterrupt)
            detail = "interrupted" if interrupted else str(error)
            if active_item is None:
                report["error"] = f"writing import history: {detail}"
            else:
                active_item.update(status="failed", error=detail)
            try:
                _save(root, record, report, "partial_failed")
            except (OSError, ValueError, KeyboardInterrupt) as history_error:
                report["history_error"] = str(history_error) or "interrupted"
            return report, 130 if interrupted else 1
        return report, 0
