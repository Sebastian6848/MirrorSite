"""Convert the 2026-09-29 PoC sample to a V1 batch without executing package code."""

import argparse
from collections import Counter
from contextlib import suppress
import fcntl
import gzip
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import stat
import sys
import tarfile
from tempfile import TemporaryDirectory


PROJECT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT))

from mirrorctl.batch import BatchError, inspect_artifact, npm_filename, open_batch, scan_tar


POC_ROOT = "mirror-test-packages-20260929"
OUTPUT_NAME = "mirror-incremental-poc-20260929.tar.gz"
POC_CHECKSUMS = "manifests/SHA256SUMS"
EXPECTED_COUNTS = {"python": 29, "npm": 92}
ARTIFACT_DIRS = {("python", "wheels"): ".whl", ("npm", "tarballs"): ".tgz"}


def sha256_file(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def checksum_path(path):
    return path.with_name(path.name + ".sha256")


def read_poc_checksums(stream, size):
    if size > 128 * 1024:
        raise BatchError(f"PoC {POC_CHECKSUMS} is too large")
    checksums = {}
    for line in stream.read().decode("utf-8").splitlines():
        match = re.fullmatch(r"([0-9a-fA-F]{64})  \./(.+)", line)
        if not match:
            raise BatchError(f"Invalid PoC {POC_CHECKSUMS} entry")
        digest, relative = match.groups()
        if relative in checksums:
            raise BatchError(f"Duplicate PoC SHA256 checksum for {relative}")
        checksums[relative] = digest.lower()
    return checksums


def stage_poc(source, staging):
    artifacts = []
    checksums = None
    actual = {}
    with scan_tar(source, require_checksum=True) as (source_digest, members):
        for name, size, stream in members:
            root, separator, relative = name.partition("/")
            if root != POC_ROOT or not separator:
                raise BatchError(f"Unexpected PoC member outside {POC_ROOT}/: {name}")
            if relative == POC_CHECKSUMS:
                checksums = read_poc_checksums(stream, size)
                continue

            parts = relative.split("/")
            suffix = ARTIFACT_DIRS.get(tuple(parts[:2]))
            if suffix is None:
                actual[relative] = hashlib.file_digest(stream, "sha256").hexdigest()
                continue
            if len(parts) != 3 or not parts[2].endswith(suffix):
                raise BatchError(f"Unexpected PoC artifact path: {relative}")
            path = staging / parts[0] / parts[2]
            path.parent.mkdir(exist_ok=True)
            with path.open("xb") as saved:
                shutil.copyfileobj(stream, saved)
            actual[relative] = sha256_file(path)
            artifacts.append((parts[0], path))

    if checksums is None:
        raise BatchError(f"PoC is missing {POC_CHECKSUMS}")
    if unexpected := actual.keys() - checksums.keys():
        raise BatchError("PoC files missing from SHA256SUMS: " + ", ".join(sorted(unexpected)))
    if missing := checksums.keys() - actual.keys():
        raise BatchError("PoC SHA256SUMS lists absent files: " + ", ".join(sorted(missing)))
    for name, digest in actual.items():
        if digest != checksums[name]:
            raise BatchError(f"PoC SHA256 checksum mismatch for {name}")

    counts = Counter(kind for kind, _ in artifacts)
    if counts != EXPECTED_COUNTS:
        raise BatchError(
            f"Expected 29 Python wheels and 92 npm tarballs in the PoC, "
            f"found {counts['python']} wheels and {counts['npm']} tarballs"
        )
    return source_digest, artifacts


def build_batch(batch_dir, source_digest, source_artifacts):
    entries = []
    for kind, path in source_artifacts:
        artifact = inspect_artifact(kind, path, check_filename=False)
        if kind == "python":
            relative = f"python/{path.name}"
        else:
            scope, _, _ = artifact.name.rpartition("/")
            filename = npm_filename(artifact.name, artifact.version)
            relative = (Path("npm") / scope / filename).as_posix()
        target = batch_dir / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        if target.exists():
            raise BatchError(f"Multiple PoC artifacts map to {relative}")
        path.rename(target)

        entry = {
            "kind": kind, "path": relative, "name": artifact.name,
            "version": artifact.version, "sha256": artifact.sha256,
        }
        if kind == "npm":
            entry["integrity"] = artifact.integrity
        entries.append(entry)

    entries.sort(key=lambda entry: entry["path"])
    manifest = {
        "schema_version": 1,
        "batch_id": f"poc-20260929-{source_digest}",
        "created_at": "2026-09-29T00:00:00Z",
        "type": "mixed",
        "artifacts": entries,
    }
    manifest_file = batch_dir / "manifest.json"
    manifest_file.write_text(json.dumps(manifest, sort_keys=True, indent=2) + "\n", encoding="utf-8")
    checksums = [f"{sha256_file(manifest_file)}  manifest.json\n"]
    checksums.extend(f"{entry['sha256']}  {entry['path']}\n" for entry in entries)
    (batch_dir / "SHA256SUMS").write_text("".join(checksums), encoding="utf-8")
    return ["manifest.json", "SHA256SUMS", *(entry["path"] for entry in entries)]


def write_batch_archive(archive, batch_dir, paths):
    with archive.open("xb") as raw:
        with gzip.GzipFile(filename="", mode="wb", fileobj=raw, mtime=0) as compressed:
            with tarfile.open(mode="w|", fileobj=compressed) as batch:
                for relative in paths:
                    path = batch_dir / relative
                    member = tarfile.TarInfo(relative)
                    member.size = path.stat().st_size
                    member.mode = 0o644
                    with path.open("rb") as stream:
                        batch.addfile(member, stream)
        raw.flush()
        os.fsync(raw.fileno())
    with checksum_path(archive).open("x", encoding="ascii") as sidecar:
        sidecar.write(f"{sha256_file(archive)}  {archive.name}\n")
        sidecar.flush()
        os.fsync(sidecar.fileno())


def refuse_input_alias(source, output):
    for original in (source, checksum_path(source)):
        for destination in (output, checksum_path(output)):
            if original.resolve() == destination.resolve():
                raise BatchError(f"Output aliases input: {destination}")
            with suppress(FileNotFoundError):
                if original.samefile(destination):
                    raise BatchError(f"Output aliases input: {destination}")


def existing_output_matches(path, staged):
    try:
        existing = path.lstat()
    except FileNotFoundError:
        return False
    if not stat.S_ISREG(existing.st_mode) or existing.st_size != staged.stat().st_size:
        raise BatchError(f"Would overwrite an existing output: {path}")
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as stream:
        if stat.S_ISREG(os.fstat(fd).st_mode):
            if hashlib.file_digest(stream, "sha256").hexdigest() == sha256_file(staged):
                return True
    raise BatchError(f"Would overwrite an existing output: {path}")


def publish_outputs(staged_archive, output):
    directory = os.open(output.parent, os.O_RDONLY | os.O_DIRECTORY)
    try:
        fcntl.flock(directory, fcntl.LOCK_EX)
        # Publish the sidecar first so a newly visible archive has its checksum.
        destinations = (checksum_path(output), output)
        pending = [(staged_archive.parent / path.name, path) for path in destinations]
        missing = [(staged, path) for staged, path in pending if not existing_output_matches(path, staged)]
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


def convert(source, output_dir):
    output = output_dir / OUTPUT_NAME
    refuse_input_alias(source, output)
    with TemporaryDirectory(prefix="mirror-poc-") as work:
        work = Path(work)
        poc_dir = work / "poc"
        poc_dir.mkdir()
        source_digest, artifacts = stage_poc(source, poc_dir)
        batch_dir = work / "batch"
        paths = build_batch(batch_dir, source_digest, artifacts)

        output_dir.mkdir(parents=True, exist_ok=True)
        with TemporaryDirectory(prefix=".convert-poc-", dir=output_dir) as staging:
            staged = Path(staging) / OUTPUT_NAME
            write_batch_archive(staged, batch_dir, paths)
            with open_batch(staged):
                pass
            publish_outputs(staged, output)
    return output


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", type=Path, default=PROJECT.parent / "Mirror-PoC/dist" / f"{POC_ROOT}.tar.gz",
                        help="PoC archive with its adjacent .sha256 file")
    parser.add_argument("--output-dir", type=Path, default=PROJECT / "dist", help="output directory (default: dist/)")
    args = parser.parse_args()
    try:
        output = convert(args.source, args.output_dir)
    except (OSError, ValueError, tarfile.TarError) as error:
        parser.exit(1, f"convert_poc: {error}\n")
    print(output)
    print(checksum_path(output))


if __name__ == "__main__":
    main()
