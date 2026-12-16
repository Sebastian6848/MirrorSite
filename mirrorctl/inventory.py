"""Read both stores and build the public, disposable inventory document."""

from collections import defaultdict
import json
from pathlib import Path
from urllib.parse import quote

from .repositories import JSON_LIMIT, RepositoryError, npm_registered_filename, npm_tarball_path
from .state import managed_directory, operation_lock, regular_file, timestamp, write_json


def _npm_directories(storage):
    for path in sorted(storage.iterdir()):
        if path.name.startswith(".") or not (path.is_dir() or path.is_symlink()):
            continue
        managed_directory(path)
        if path.name.startswith("@"):
            for project in sorted(path.iterdir()):
                managed_directory(project)
                yield f"{path.name}/{project.name}", project
        else:
            yield path.name, path


def _npm_files(config, storage):
    from .batch import inspect_artifact

    for name, directory in _npm_directories(storage):
        metadata_path = directory / "package.json"
        if not regular_file(metadata_path):
            raise RepositoryError(f"{name}: missing npm storage metadata")
        try:
            with metadata_path.open("rb") as stream:
                data = stream.read(JSON_LIMIT + 1)
            if len(data) > JSON_LIMIT:
                raise ValueError
            metadata = json.loads(data)
            versions = metadata["versions"]
            if metadata["name"] != name or not isinstance(versions, dict):
                raise ValueError
        except (KeyError, ValueError, TypeError):
            raise RepositoryError(f"{name}: invalid npm storage metadata") from None

        registered = set()
        for version, release in versions.items():
            if not isinstance(release, dict) or not isinstance(release.get("dist"), dict):
                raise RepositoryError(f"{name}@{version}: missing npm dist metadata")
            dist = release["dist"]
            filename = npm_registered_filename(name, version, dist)
            path = directory / filename
            if not regular_file(path):
                raise RepositoryError(f"{name}@{version}: missing npm attachment")
            artifact = inspect_artifact("npm", path, check_filename=False)
            if (artifact.name, artifact.version) != (name, version):
                raise RepositoryError(f"{name}@{version}: npm storage and tarball metadata differ")
            if dist.get("integrity") not in (None, artifact.integrity):
                raise RepositoryError(f"{name}@{version}: npm storage and tarball SHA512 differ")
            registered.add(filename)
            url = config.npm_prefix + npm_tarball_path(name, filename)
            yield artifact, url

        if {path.name for path in directory.glob("*.tgz")} - registered:
            raise RepositoryError(f"{name}: unregistered npm attachment in storage")


def _python_files(config, packages):
    from .batch import inspect_artifact

    for path in sorted(packages.glob("*.whl")):
        if regular_file(path):
            artifact = inspect_artifact("python", path)
            yield artifact, f"{config.pypi_prefix}/packages/{quote(path.name, safe='')}"


def _summarize(files, order):
    projects = defaultdict(dict)
    for artifact, url in files:
        entry = {"filename": artifact.path.name, "sha256": artifact.sha256, "url": url}
        if artifact.integrity is not None:
            entry["integrity"] = artifact.integrity
        # PEP 440 equates some spellings. SemVer build metadata denotes a
        # distinct npm release even when it has equal precedence.
        identity = artifact.version if artifact.kind == "npm" else order(artifact.version)
        _, attachments = projects[artifact.name].setdefault(identity, (artifact.version, []))
        attachments.append(entry)

    rows = []
    counts = {"projects": len(projects), "versions": 0, "files": 0}
    for name, versions in sorted(projects.items()):
        releases = []
        counts["versions"] += len(versions)
        ordered = sorted(versions.values(), key=lambda release: (order(release[0]), release[0]), reverse=True)
        for version, files in ordered:
            attachments = sorted(files, key=lambda row: row["filename"])
            counts["files"] += len(attachments)
            releases.append({"version": version, "files": attachments})
        rows.append({"name": name, "versions": releases})
    return {"counts": counts, "projects": rows}


def inventory(config):
    from .semver import semver_key

    def version_key(value):
        from packaging.version import Version

        return Version(value)

    root = Path(config.root)
    packages = managed_directory(root / "python/packages")
    storage = managed_directory(root / "npm/storage")
    return {
        "schema_version": 1, "generated_at": timestamp(),
        "repositories": {
            "python": _summarize(_python_files(config, packages), version_key),
            "npm": _summarize(_npm_files(config, storage), semver_key),
        },
    }


def rebuild_index(config):
    root = Path(config.root)
    with operation_lock(root):
        web = managed_directory(root / "web")
        data = inventory(config)
        write_json(web / "inventory.json", data, 0o644)
    return data
