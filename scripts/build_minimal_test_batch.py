"""Deterministically generate a minimal V1 offline test incremental batch."""

import argparse
from base64 import b64encode, urlsafe_b64encode
from contextlib import suppress
import fcntl
import gzip
import hashlib
import io
import json
import os
from pathlib import Path
import stat
import sys
import tarfile
from tempfile import TemporaryDirectory
from zipfile import ZIP_DEFLATED, ZipFile, ZipInfo


PROJECT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT))

from mirrorctl.batch import BatchError, inspect_artifact, npm_filename, open_batch  # noqa: E402


FIXED_ZIP_TIME = (2026, 12, 17, 0, 0, 0)
CREATED_AT = "2026-12-17T00:00:00Z"


def _sha256_file(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def _checksum_path(path: Path) -> Path:
    return path.with_name(path.name + ".sha256")


def _make_wheel(directory: Path, dist_name: str, version: str, module_name: str, source: str,
                requires: tuple[str, ...] = ()) -> Path:
    package = dist_name.replace("_", "-")
    info_dir = f"{module_name}-{version}.dist-info"
    metadata_lines = [
        "Metadata-Version: 2.1",
        f"Name: {package}",
        f"Version: {version}",
        "Summary: MirrorSite offline smoke test package",
    ]
    for requirement in requires:
        metadata_lines.append(f"Requires-Dist: {requirement}")
    files = {
        f"{module_name}.py": source,
        f"{info_dir}/METADATA": "\n".join(metadata_lines) + "\n\n",
        f"{info_dir}/WHEEL": "Wheel-Version: 1.0\nRoot-Is-Purelib: true\nTag: py3-none-any\n",
    }
    output = directory / f"{module_name}-{version}-py3-none-any.whl"
    with ZipFile(output, "w") as wheel:
        records = []
        for relative, text in sorted(files.items()):
            raw = text.encode("utf-8")
            entry = ZipInfo(relative, date_time=FIXED_ZIP_TIME)
            entry.compress_type = ZIP_DEFLATED
            entry.external_attr = 0o644 << 16
            wheel.writestr(entry, raw)
            digest = urlsafe_b64encode(hashlib.sha256(raw).digest()).rstrip(b"=").decode("ascii")
            records.append(f"{relative},sha256={digest},{len(raw)}\n")
        record_info = ZipInfo(f"{info_dir}/RECORD", date_time=FIXED_ZIP_TIME)
        record_info.compress_type = ZIP_DEFLATED
        record_info.external_attr = 0o644 << 16
        wheel.writestr(record_info, ("".join(records) + f"{info_dir}/RECORD,,\n").encode("utf-8"))
    return output


def _make_npm_tarball(directory: Path, name: str, version: str, index_js: str,
                      dependencies: dict[str, str] | None = None) -> Path:
    scope, _, _ = name.rpartition("/")
    target_dir = directory / scope if scope else directory
    target_dir.mkdir(parents=True, exist_ok=True)
    output = target_dir / npm_filename(name, version)

    pkg_json: dict = {
        "name": name,
        "version": version,
        "description": "MirrorSite offline smoke test package",
        "main": "index.js",
    }
    if dependencies:
        pkg_json["dependencies"] = dependencies

    files = [
        ("package/package.json", json.dumps(pkg_json, sort_keys=True, indent=2) + "\n"),
        ("package/index.js", index_js),
    ]
    with output.open("wb") as raw:
        with gzip.GzipFile(filename="", mode="wb", fileobj=raw, mtime=0) as compressed:
            with tarfile.open(mode="w|", fileobj=compressed) as archive:
                for relative, text in files:
                    payload = text.encode("utf-8")
                    member = tarfile.TarInfo(relative)
                    member.size = len(payload)
                    member.mode = 0o644
                    member.mtime = 0
                    archive.addfile(member, io.BytesIO(payload))
    return output


def _existing_output_matches(path: Path, staged: Path) -> bool:
    try:
        existing = path.lstat()
    except FileNotFoundError:
        return False
    if not stat.S_ISREG(existing.st_mode) or existing.st_size != staged.stat().st_size:
        raise BatchError(f"Would overwrite an existing output: {path}")
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as stream:
        if stat.S_ISREG(os.fstat(fd).st_mode):
            if hashlib.file_digest(stream, "sha256").hexdigest() == _sha256_file(staged):
                return True
    raise BatchError(f"Would overwrite an existing output: {path}")


def _publish_outputs(staged_archive: Path, output: Path) -> None:
    directory = os.open(output.parent, os.O_RDONLY | os.O_DIRECTORY)
    try:
        fcntl.flock(directory, fcntl.LOCK_EX)
        destinations = (_checksum_path(output), output)
        pending = [(staged_archive.parent / path.name, path) for path in destinations]
        missing = [(staged, path) for staged, path in pending if not _existing_output_matches(path, staged)]
        published = []
        try:
            for staged, path in missing:
                os.link(staged, path)
                published.append((staged, path))
                os.fsync(directory)
        except OSError:
            for staged, path in reversed(published):
                with suppress(OSError):
                    if path.samefile(staged):
                        path.unlink()
            with suppress(OSError):
                os.fsync(directory)
            raise
    finally:
        os.close(directory)


def build_minimal_batch(output_dir: Path, *, version: str | None = None, batch_id: str | None = None) -> Path:
    resolved_version = version or (PROJECT / "VERSION").read_text(encoding="utf-8").strip()
    resolved_batch_id = batch_id or f"minimal-smoke-v{resolved_version}"
    output_name = f"mirror-test-minimal-v{resolved_version}.tar.gz"
    output = output_dir / output_name

    with TemporaryDirectory(prefix="mirror-minimal-") as work:
        batch_dir = Path(work) / "batch"
        py_dir = batch_dir / "python"
        npm_dir = batch_dir / "npm"
        py_dir.mkdir(parents=True)
        npm_dir.mkdir(parents=True)

        artifact_paths: list[tuple[str, Path]] = [
            ("python", _make_wheel(
                py_dir, "mirror-smoke-core", "1.0.0", "mirror_smoke_core",
                'VALUE = "core-1.0.0"\n',
            )),
            ("python", _make_wheel(
                py_dir, "mirror-smoke-app", "1.0.0", "mirror_smoke_app",
                'import mirror_smoke_core\nVALUE = mirror_smoke_core.VALUE + "+app-1.0.0"\n',
                requires=("mirror-smoke-core == 1.0.0",),
            )),
            ("python", _make_wheel(
                py_dir, "mirror-smoke-cli", "1.2.0", "mirror_smoke_cli",
                'import mirror_smoke_app\nVALUE = mirror_smoke_app.VALUE + "+cli-1.2.0"\n',
                requires=("mirror-smoke-app >= 1.0.0",),
            )),
            ("npm", _make_npm_tarball(
                npm_dir, "mirror-smoke-base", "1.0.0",
                'module.exports = { base: "1.0.0" };\n',
            )),
            ("npm", _make_npm_tarball(
                npm_dir, "mirror-smoke-kit", "1.1.0",
                'var base = require("mirror-smoke-base");\n'
                'module.exports = { base: base.base, kit: "1.1.0" };\n',
                dependencies={"mirror-smoke-base": "1.0.0"},
            )),
            ("npm", _make_npm_tarball(
                npm_dir, "@mirrorsite/smoke-scoped", "1.0.0",
                'var kit = require("mirror-smoke-kit");\n'
                'module.exports = { base: kit.base, kit: kit.kit, scoped: "1.0.0" };\n',
                dependencies={"mirror-smoke-kit": "1.1.0"},
            )),
            ("npm", _make_npm_tarball(
                npm_dir, "@mirrorsite/smoke-scoped", "2.0.0-alpha.1",
                'var kit = require("mirror-smoke-kit");\n'
                'module.exports = { base: kit.base, kit: kit.kit, scoped: "2.0.0-alpha.1" };\n',
                dependencies={"mirror-smoke-kit": "1.1.0"},
            )),
        ]

        entries = []
        for kind, path in artifact_paths:
            artifact = inspect_artifact(kind, path)
            relative = path.relative_to(batch_dir).as_posix()
            entry = {
                "kind": kind,
                "path": relative,
                "name": artifact.name,
                "version": artifact.version,
                "sha256": artifact.sha256,
            }
            if artifact.integrity is not None:
                entry["integrity"] = artifact.integrity
            entries.append(entry)

        entries.sort(key=lambda item: item["path"])
        manifest = {
            "schema_version": 1,
            "batch_id": resolved_batch_id,
            "created_at": CREATED_AT,
            "type": "mixed",
            "artifacts": entries,
        }
        manifest_file = batch_dir / "manifest.json"
        manifest_file.write_text(json.dumps(manifest, sort_keys=True, indent=2) + "\n", encoding="utf-8")
        checksums = [f"{_sha256_file(manifest_file)}  manifest.json\n"]
        checksums.extend(f"{entry['sha256']}  {entry['path']}\n" for entry in entries)
        (batch_dir / "SHA256SUMS").write_text("".join(checksums), encoding="utf-8")

        ordered_paths = ["manifest.json", "SHA256SUMS", *(entry["path"] for entry in entries)]
        output_dir.mkdir(parents=True, exist_ok=True)
        with TemporaryDirectory(prefix=".minimal-batch-", dir=output_dir) as staging:
            staged = Path(staging) / output_name
            with staged.open("xb") as raw:
                with gzip.GzipFile(filename="", mode="wb", fileobj=raw, mtime=0) as compressed:
                    with tarfile.open(mode="w|", fileobj=compressed) as batch:
                        for relative in ordered_paths:
                            path = batch_dir / relative
                            member = tarfile.TarInfo(relative)
                            member.size = path.stat().st_size
                            member.mode = 0o644
                            member.mtime = 0
                            with path.open("rb") as stream:
                                batch.addfile(member, stream)
                raw.flush()
                os.fsync(raw.fileno())
            with _checksum_path(staged).open("x", encoding="ascii") as sidecar:
                sidecar.write(f"{_sha256_file(staged)}  {staged.name}\n")
                sidecar.flush()
                os.fsync(sidecar.fileno())
            with open_batch(staged):
                pass
            _publish_outputs(staged, output)
    return output


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output-dir", type=Path, default=PROJECT / "dist", help="output directory (default: dist/)")
    parser.add_argument("--version", help="override version label (defaults to VERSION)")
    parser.add_argument("--batch-id", help="override V1 batch_id")
    args = parser.parse_args()
    try:
        output = build_minimal_batch(args.output_dir, version=args.version, batch_id=args.batch_id)
    except (OSError, ValueError, tarfile.TarError) as error:
        parser.exit(1, f"build_minimal_test_batch: {error}\n")
    print(output)
    print(_checksum_path(output))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
