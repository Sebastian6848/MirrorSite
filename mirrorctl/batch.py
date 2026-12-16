"""Validate offline V1 batches and inspect package bytes without installing them."""

import base64
from contextlib import contextmanager
import csv
from dataclasses import dataclass
from datetime import datetime
from email import policy
from email.parser import BytesParser
import gzip
import hashlib
import io
import json
import math
import os
from pathlib import Path
import re
import stat
import struct
import tarfile
from tempfile import TemporaryDirectory, TemporaryFile
from typing import BinaryIO
import zipfile
import zlib

from .semver import semver_key


MAX_BATCH_FILES = 10_000
MAX_BATCH_BYTES = 2 * 1024**3
MAX_BATCH_FILE_BYTES = 256 * 1024**2
MAX_NPM_TARBALL_BYTES = 90 * 1024**2
MAX_ARTIFACT_MEMBERS = 20_000
MAX_ARTIFACT_UNPACKED_BYTES = 512 * 1024**2
MAX_METADATA_BYTES = 1024**2
MAX_MANIFEST_BYTES = 8 * 1024**2
MAX_ARCHIVE_HEADER_BYTES = 64 * 1024
MAX_TAR_EXTENSIONS_BYTES = 16 * 1024**2
MAX_ZIP_DIRECTORY_BYTES = 32 * 1024**2
_CHUNK = 1024**2
_SHA256 = re.compile(r"[0-9a-f]{64}")
_BATCH_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,99}")
_NPM_PART = r"[a-z0-9_-][a-z0-9._-]*"
_NPM_NAME = re.compile(rf"(?:@{_NPM_PART}/)?{_NPM_PART}")
_CREATED_AT = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d{1,6})?Z", re.ASCII)
_SAFE_READ_FLAGS = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK


class BatchError(ValueError):
    """A batch or artifact failed offline validation."""


@dataclass(frozen=True)
class Artifact:
    kind: str
    path: Path
    name: str
    version: str
    sha256: str
    integrity: str | None = None
    metadata: dict | None = None


@dataclass(frozen=True)
class Batch:
    batch_id: str
    manifest_sha256: str
    archive_sha256: str | None
    artifacts: tuple[Artifact, ...]


def _relative_path(name: str) -> str:
    parts = name.split("/")
    if (not name or len(name) > 4095 or len(parts) > 64
            or any(part in {"", ".", ".."} or len(part.encode("utf-8", errors="surrogatepass")) > 255
                   for part in parts)
            or "\\" in name or ":" in name
            or any(ord(char) < 32 or 127 <= ord(char) <= 159 or 0xD800 <= ord(char) <= 0xDFFF
                   for char in name)):
        raise BatchError(f"unsafe archive or batch path: {name!r}")
    return name


class _Members:
    """Track declared paths and directories implied by member names."""

    def __init__(self, count_limit: int, size_limit: int, file_limit: int):
        self.count_limit = count_limit
        self.size_limit = size_limit
        self.file_limit = file_limit
        self.paths: dict[str, bool] = {}
        self.directories: set[str] = set()
        self.size = 0

    def add(self, name: str, directory: bool, size: int) -> None:
        _relative_path(name)
        if name in self.paths or (not directory and name in self.directories):
            raise BatchError(f"duplicate or conflicting archive member: {name!r}")
        if size < 0 or size > self.file_limit or (directory and size):
            raise BatchError(f"archive member has an invalid or excessive size: {name!r}")
        if len(self.paths) >= self.count_limit or self.size + size > self.size_limit:
            raise BatchError("archive member count or total size exceeds the limit")
        self.paths[name] = directory
        self.size += size
        if directory:
            self.directories.add(name)
        while "/" in name:
            name = name.rsplit("/", 1)[0]
            if self.paths.get(name) is False:
                raise BatchError(f"archive file conflicts with a directory: {name!r}")
            self.directories.add(name)


class _LimitedReader:
    def __init__(self, source: BinaryIO, limit: int):
        self.source = source
        self.remaining = limit

    def read(self, size: int) -> bytes:
        data = self.source.read(min(size, self.remaining + 1))
        self.remaining -= len(data)
        if self.remaining < 0:
            raise BatchError("decompressed tar stream exceeds the size limit")
        return data


class _CheckedTarInfo(tarfile.TarInfo):
    @classmethod
    def frombuf(cls, buf, encoding, errors):
        try:
            return super().frombuf(buf, encoding, errors)
        except tarfile.EOFHeaderError:
            raise
        except tarfile.HeaderError as exc:
            raise BatchError(f"invalid tar header: {exc}") from exc

    def _proc_member(self, archive):
        extensions = (
            tarfile.XHDTYPE, tarfile.XGLTYPE, tarfile.SOLARIS_XHDTYPE,
            tarfile.GNUTYPE_LONGNAME, tarfile.GNUTYPE_LONGLINK,
        )
        if self.type == tarfile.GNUTYPE_SPARSE:
            raise BatchError("sparse tar members are unsupported")
        if self.type not in extensions:
            return super()._proc_member(archive)
        depth = getattr(archive, "_extension_depth", 0)
        if not 0 <= self.size <= MAX_ARCHIVE_HEADER_BYTES or depth >= 4:
            raise BatchError("tar extension header is oversized or nested too deeply")
        archive._extension_depth = depth + 1
        try:
            return super()._proc_member(archive)
        except tarfile.HeaderError as exc:
            raise BatchError(f"invalid tar extension header: {exc}") from exc
        finally:
            archive._extension_depth = depth

    def _proc_gnusparse_00(self, *_):
        raise BatchError("sparse tar members are unsupported")

    _proc_gnusparse_01 = _proc_gnusparse_00
    _proc_gnusparse_10 = _proc_gnusparse_00


def _tar_files(archive: tarfile.TarFile, members: _Members, *, allow_root=False, prefix=None):
    root_seen = False
    for member in archive:
        directory = member.isdir()
        if not directory and member.type not in (tarfile.REGTYPE, tarfile.AREGTYPE):
            raise BatchError(f"tar member is a link or special file: {member.name!r}")
        if member.sparse is not None:
            raise BatchError(f"sparse tar member: {member.name!r}")
        name = member.name
        if allow_root and name in {".", "./"} and directory and not root_seen and not member.size:
            root_seen = True
            continue
        if allow_root and name.startswith("./"):
            name = name[2:]
        if prefix and name != prefix and not name.startswith(prefix + "/"):
            raise BatchError(f"tar member lies outside {prefix}/: {name!r}")
        if prefix and name == prefix and not directory:
            raise BatchError(f"invalid tar directory: {name!r}")
        members.add(name, directory, member.size)
        if not directory:
            stream = archive.extractfile(member)
            if stream is None:
                raise BatchError(f"cannot read tar member: {name!r}")
            with stream:
                yield name, member.size, stream

    # tarfile stops at the first zero block. Require the second, then read through gzip's CRC.
    if archive.fileobj.read(tarfile.BLOCKSIZE) != bytes(tarfile.BLOCKSIZE):
        raise BatchError("invalid tar end marker")
    while block := archive.fileobj.read(_CHUNK):
        if block.strip(b"\0"):
            raise BatchError("unexpected data after tar end marker")


@contextmanager
def _regular_file(path, *, dir_fd=None):
    def check(info):
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise BatchError(f"expected a regular file with a single link: {str(path)!r}")

    check(os.stat(path, dir_fd=dir_fd, follow_symlinks=False))
    fd = os.open(path, _SAFE_READ_FLAGS, dir_fd=dir_fd)
    try:
        info = os.fstat(fd)
        check(info)
        with os.fdopen(fd, "rb", closefd=False) as stream:
            yield stream, info.st_size
    finally:
        os.close(fd)


def _copy_stream(source: BinaryIO, target: BinaryIO, size: int, digest=None) -> None:
    remaining = size
    while remaining and (data := source.read(min(remaining, _CHUNK))):
        remaining -= len(data)
        target.write(data)
        if digest is not None:
            digest.update(data)
    if remaining or source.read(1):
        raise BatchError("file size changed or did not match its archive header")


def _read_limited(path: Path, limit: int) -> bytes:
    with _regular_file(path) as (stream, size):
        if size > limit or len(data := stream.read(limit + 1)) != size:
            raise BatchError(f"file exceeds its size limit or changed: {path.name!r}")
        return data


def _tar_archive(gzip_stream, members):
    # Count even gzip-decoded bytes skipped by tarfile, including tar/PAX padding.
    limit = (members.size_limit + (members.count_limit + 1) * 1024
             + MAX_TAR_EXTENSIONS_BYTES + tarfile.RECORDSIZE)
    return tarfile.open(fileobj=_LimitedReader(gzip_stream, limit), mode="r|", tarinfo=_CheckedTarInfo)


def _archive_expected_digest(source: Path, required: bool) -> str | None:
    sidecar = source.with_name(source.name + ".sha256")
    try:
        data = _read_limited(sidecar, 4096).decode("utf-8")
    except FileNotFoundError:
        if required:
            raise BatchError(f"missing archive checksum sidecar: {sidecar.name!r}") from None
        return None
    lines = data.splitlines()
    if len(lines) != 1:
        raise BatchError("archive checksum sidecar must have one entry")
    digest, separator, name = lines[0].partition("  ")
    if not separator or not _SHA256.fullmatch(digest) or name != source.name:
        raise BatchError("archive checksum sidecar must match the archive filename")
    return digest


@contextmanager
def scan_tar(source: Path, *, require_checksum: bool = False, _members=None):
    """Yield the verified archive digest and a forward-only iterator over regular files.

    Consume each member stream before advancing. The input archive is snapshotted
    privately, and the gzip trailer is verified before leaving a successful scan.
    """
    source = Path(source)
    if not source.name.endswith(".tar.gz"):
        raise BatchError("expected a .tar.gz archive")
    members = _members or _Members(MAX_BATCH_FILES, MAX_BATCH_BYTES, MAX_BATCH_FILE_BYTES)
    try:
        with TemporaryFile() as snapshot:
            expected = _archive_expected_digest(source, require_checksum)
            digest = hashlib.sha256()
            with _regular_file(source) as (stream, size):
                if size > MAX_BATCH_BYTES + MAX_TAR_EXTENSIONS_BYTES + MAX_BATCH_FILES * 1024:
                    raise BatchError("compressed archive exceeds the size limit")
                _copy_stream(stream, snapshot, size, digest)
            actual = digest.hexdigest()
            if expected is not None and actual != expected:
                raise BatchError("archive SHA256 mismatch")
            snapshot.seek(0)
            with gzip.GzipFile(fileobj=snapshot) as unpacked:
                with _tar_archive(unpacked, members) as archive:
                    files = _tar_files(archive, members, allow_root=True)
                    yield actual, files
                    for _ in files:
                        pass
    except (tarfile.TarError, OSError, EOFError, UnicodeError, zlib.error) as exc:
        raise BatchError(f"cannot read batch archive {source.name!r}: {exc}") from exc


def _stage_directory(source: Path, target: Path, members: _Members) -> None:
    def copy_directory(fd: int, parent: str) -> None:
        with os.scandir(fd) as entries:
            for entry in entries:
                name = f"{parent}/{entry.name}" if parent else entry.name
                if entry.is_dir(follow_symlinks=False):
                    members.add(name, True, 0)
                    child_fd = os.open(entry.name, _SAFE_READ_FLAGS | os.O_DIRECTORY, dir_fd=fd)
                    try:
                        copy_directory(child_fd, name)
                    finally:
                        os.close(child_fd)
                else:
                    with _regular_file(entry.name, dir_fd=fd) as (stream, size):
                        members.add(name, False, size)
                        _stage_file(target, name, stream, size)

    fd = os.open(source, _SAFE_READ_FLAGS | os.O_DIRECTORY)
    try:
        copy_directory(fd, "")
    finally:
        os.close(fd)


def _stage_file(target: Path, name: str, stream: BinaryIO, size: int) -> None:
    path = target / name
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("xb") as outfile:
        _copy_stream(stream, outfile, size)


def _strict_json(data: bytes, description: str) -> dict:
    def unique_keys(pairs):
        result = {}
        for key, value in pairs:
            if key in result:
                raise BatchError(f"duplicate key in {description}: {key!r}")
            result[key] = value
        return result

    def invalid_constant(value):
        raise BatchError(f"invalid JSON number in {description}: {value}")

    def finite_float(value):
        number = float(value)
        if not math.isfinite(number):
            return invalid_constant(value)
        return number

    try:
        document = json.loads(data.decode("utf-8"), object_pairs_hook=unique_keys,
                              parse_constant=invalid_constant, parse_float=finite_float)
    except (ValueError, RecursionError) as exc:
        raise BatchError(f"invalid {description}: {exc}") from exc
    if not isinstance(document, dict):
        raise BatchError(f"{description} must be a JSON object")
    return document


def npm_filename(name: str, version: str) -> str:
    """Return the registry tarball basename for a validated npm name and version."""
    if (not isinstance(name, str) or len(name) > 214 or not _NPM_NAME.fullmatch(name)
            or {"node_modules", "favicon.ico"} & set(name.removeprefix("@").split("/"))):
        raise BatchError(f"invalid npm package name: {name!r}")
    try:
        semver_key(version)
    except ValueError as exc:
        raise BatchError(str(exc)) from exc
    return _relative_path(f"{name.rsplit('/', 1)[-1]}-{version}.tgz")


def _npm_metadata(stream: BinaryIO, path: Path, check_filename: bool) -> dict:
    members = _Members(MAX_ARTIFACT_MEMBERS, MAX_ARTIFACT_UNPACKED_BYTES,
                       MAX_ARTIFACT_UNPACKED_BYTES)
    document = None
    with gzip.GzipFile(fileobj=stream) as unpacked:
        with _tar_archive(unpacked, members) as archive:
            for name, size, contents in _tar_files(archive, members, prefix="package"):
                if name == "package/package.json":
                    if size > MAX_METADATA_BYTES:
                        raise BatchError("npm package.json exceeds the size limit")
                    document = _strict_json(contents.read(), "npm package.json")
    if document is None:
        raise BatchError("npm tarball is missing package/package.json")
    expected = npm_filename(document.get("name"), document.get("version"))
    if check_filename and path.name != expected:
        raise BatchError(f"npm filename does not match package.json: expected {expected!r}")
    return document


def _wheel_headers(archive: zipfile.ZipFile, member: zipfile.ZipInfo):
    if member.file_size > MAX_METADATA_BYTES:
        raise BatchError(f"wheel metadata exceeds the size limit: {member.filename!r}")
    message = BytesParser(policy=policy.default).parsebytes(archive.read(member), headersonly=True)
    if message.defects:
        raise BatchError(f"malformed wheel metadata: {member.filename!r}")
    return message


def _header(message, name: str) -> str:
    values = message.get_all(name, [])
    if len(values) != 1 or not values[0] or getattr(values[0], "defects", ()):
        raise BatchError(f"wheel must contain one valid {name} header")
    return str(values[0])


def _wheel_record(archive, files, record_path):
    record = files[record_path]
    if record.file_size > MAX_MANIFEST_BYTES:
        raise BatchError("wheel RECORD exceeds the size limit")
    signatures = {record_path + ".jws", record_path + ".p7s"} & files.keys()
    expected = files.keys() - signatures
    seen = set()
    with archive.open(record) as raw, io.TextIOWrapper(raw, encoding="utf-8", newline="") as text:
        for row in csv.reader(text, strict=True):
            if len(row) != 3:
                raise BatchError("invalid wheel RECORD row")
            name, digest, size = row
            if name not in expected or name in seen:
                raise BatchError(f"unexpected or duplicate wheel RECORD file: {name!r}")
            seen.add(name)
            if name == record_path:
                if digest or size:
                    raise BatchError("wheel RECORD self-entry must have empty hash and size")
                continue
            algorithm, separator, value = digest.partition("=")
            if (not separator or algorithm not in {
                    "sha256", "sha384", "sha512", "sha3_256", "sha3_384", "sha3_512",
                    "blake2b", "blake2s"} or size != str(files[name].file_size)):
                raise BatchError(f"invalid wheel RECORD hash or size for {name!r}")
            with archive.open(files[name]) as contents:
                actual = hashlib.file_digest(contents, algorithm).digest()
            encoded = base64.urlsafe_b64encode(actual).decode("ascii").rstrip("=")
            if value != encoded:
                raise BatchError(f"wheel RECORD digest mismatch for {name!r}")
    if seen != expected:
        raise BatchError("wheel RECORD does not cover every wheel file")
    for name in signatures:
        with archive.open(files[name]) as contents:
            for _ in iter(lambda: contents.read(_CHUNK), b""):
                pass


def _check_zip_directory(stream: BinaryIO) -> None:
    # zipfile loads the central directory eagerly and does not verify its entry count.
    trailer = zipfile._EndRecData(stream)
    if trailer is None:
        raise BatchError("wheel is missing its ZIP directory")
    size = trailer[zipfile._ECD_SIZE]
    end = trailer[zipfile._ECD_LOCATION]
    count = trailer[zipfile._ECD_ENTRIES_TOTAL]
    if trailer[zipfile._ECD_SIGNATURE] == zipfile.stringEndArchive64:
        end -= zipfile.sizeEndCentDir64 + zipfile.sizeEndCentDir64Locator
    start = end - size
    if (start <= 0 or not 0 < size <= MAX_ZIP_DIRECTORY_BYTES
            or not 0 < count <= MAX_ARTIFACT_MEMBERS):
        raise BatchError("wheel ZIP directory size or entry count exceeds its limit")

    stream.seek(start)
    for _ in range(count):
        if stream.tell() + zipfile.sizeCentralDir > end:
            raise BatchError("invalid wheel ZIP directory entry count")
        fields = struct.unpack(zipfile.structCentralDir, stream.read(zipfile.sizeCentralDir))
        if fields[0] != zipfile.stringCentralDir:
            raise BatchError("invalid wheel ZIP directory entry")
        stream.seek(fields[zipfile._CD_FILENAME_LENGTH] + fields[zipfile._CD_EXTRA_FIELD_LENGTH]
                    + fields[zipfile._CD_COMMENT_LENGTH], os.SEEK_CUR)
    if stream.tell() != end:
        raise BatchError("invalid wheel ZIP directory bounds or entry count")


def _wheel_identity(stream: BinaryIO, path: Path) -> tuple[str, str]:
    try:
        from packaging.tags import parse_tag
        from packaging.utils import canonicalize_name, parse_wheel_filename
        from packaging.version import Version
    except ImportError as exc:
        raise BatchError("wheel validation requires packaging from the private venv/wheelhouse") from exc

    name, version, build, tags = parse_wheel_filename(path.name)
    limits = _Members(MAX_ARTIFACT_MEMBERS, MAX_ARTIFACT_UNPACKED_BYTES,
                      MAX_ARTIFACT_UNPACKED_BYTES)
    _check_zip_directory(stream)
    with zipfile.ZipFile(stream) as archive:
        files = {}
        for member in archive.infolist():
            directory = member.is_dir()
            mode = stat.S_IFMT(member.external_attr >> 16)
            if mode not in (0, stat.S_IFDIR if directory else stat.S_IFREG):
                raise BatchError(f"wheel member is a link or special file: {member.orig_filename!r}")
            if member.flag_bits & 1:
                raise BatchError(f"wheel member is encrypted: {member.orig_filename!r}")
            if member.compress_type not in {zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED}:
                raise BatchError(f"unsupported wheel ZIP compression: {member.orig_filename!r}")
            if member.compress_type == zipfile.ZIP_STORED and member.compress_size != member.file_size:
                raise BatchError(f"invalid stored wheel ZIP member size: {member.orig_filename!r}")
            relative = member.orig_filename.removesuffix("/") if directory else member.orig_filename
            limits.add(relative, directory, member.file_size)
            if not directory:
                files[relative] = member

        dist_infos = {directory for directory in limits.directories
                      if "/" not in directory and directory.endswith(".dist-info")}
        if len(dist_infos) != 1:
            raise BatchError("wheel must have exactly one top-level .dist-info directory")
        dist_info = dist_infos.pop()
        distribution, _, dist_version = dist_info.removesuffix(".dist-info").rpartition("-")
        if canonicalize_name(distribution, validate=True) != name or Version(dist_version) != version:
            raise BatchError("wheel .dist-info directory does not match the filename")
        metadata, wheel, record = (f"{dist_info}/{item}" for item in ("METADATA", "WHEEL", "RECORD"))
        if not {metadata, wheel, record} <= files.keys():
            raise BatchError("wheel is missing METADATA, WHEEL, or RECORD")

        metadata_headers = _wheel_headers(archive, files[metadata])
        _header(metadata_headers, "Metadata-Version")
        if (canonicalize_name(_header(metadata_headers, "Name"), validate=True) != name
                or Version(_header(metadata_headers, "Version")) != version):
            raise BatchError("wheel METADATA name or version does not match the filename")

        wheel_headers = _wheel_headers(archive, files[wheel])
        if not re.fullmatch(r"1\.[0-9]+", _header(wheel_headers, "Wheel-Version")):
            raise BatchError("unsupported Wheel-Version")
        if _header(wheel_headers, "Root-Is-Purelib") not in {"true", "false"}:
            raise BatchError("invalid wheel Root-Is-Purelib")
        wheel_build = wheel_headers.get_all("Build", [])
        if wheel_build and (not build or _header(wheel_headers, "Build") != path.name.split("-")[2]):
            raise BatchError("wheel build tag does not match the filename")
        declared_tags = set()
        for value in wheel_headers.get_all("Tag", []):
            compressed = value.split("-")
            if len(compressed) != 3 or math.prod(part.count(".") + 1 for part in compressed) > len(tags):
                raise BatchError("wheel compatibility tags do not match the filename")
            expanded = parse_tag(value)
            if not expanded <= tags:
                raise BatchError("wheel compatibility tags do not match the filename")
            declared_tags.update(expanded)
        if declared_tags != tags:
            raise BatchError("wheel compatibility tags do not match the filename")
        _wheel_record(archive, files, record)
    return name, str(version)


def inspect_artifact(kind: str, path: Path, *, check_filename: bool = True) -> Artifact:
    """Validate wheel or npm tarball metadata and digest the original file bytes."""
    path = Path(path)
    if kind not in {"python", "npm"}:
        raise BatchError(f"unsupported artifact kind: {kind!r}")
    try:
        with _regular_file(path) as (stream, size):
            limit = MAX_NPM_TARBALL_BYTES if kind == "npm" else MAX_BATCH_FILE_BYTES
            if not 0 < size <= limit:
                raise BatchError(f"artifact exceeds its file size limit or is empty: {path.name!r}")
            sha256 = hashlib.sha256()
            sha512 = hashlib.sha512() if kind == "npm" else None
            remaining = size
            while remaining and (data := stream.read(min(remaining, _CHUNK))):
                remaining -= len(data)
                sha256.update(data)
                if sha512 is not None:
                    sha512.update(data)
            if remaining or stream.read(1):
                raise BatchError(f"artifact size changed: {path.name!r}")
            stream.seek(0)
            if sha512 is None:
                name, version = _wheel_identity(stream, path)
                return Artifact(kind, path, name, version, sha256.hexdigest())
            if not path.name.endswith(".tgz"):
                raise BatchError("npm artifact must have a .tgz filename")
            document = _npm_metadata(stream, path, check_filename)
            integrity = "sha512-" + base64.b64encode(sha512.digest()).decode("ascii")
            return Artifact(kind, path, document["name"], document["version"],
                            sha256.hexdigest(), integrity, document)
    except BatchError:
        raise
    except (ValueError, TypeError, OSError, EOFError, RuntimeError, NotImplementedError, tarfile.TarError,
            zipfile.BadZipFile, csv.Error, struct.error, zlib.error) as exc:
        raise BatchError(f"invalid {kind} artifact {path.name!r}: {exc}") from exc


def _read_manifest(directory: Path) -> tuple[dict, str]:
    data = _read_limited(directory / "manifest.json", MAX_MANIFEST_BYTES)
    manifest = _strict_json(data, "manifest.json")
    if (set(manifest) != {"schema_version", "batch_id", "created_at", "type", "artifacts"}
            or type(manifest["schema_version"]) is not int or manifest["schema_version"] != 1):
        raise BatchError("invalid V1 manifest fields or schema version")
    if not isinstance(manifest["batch_id"], str) or not _BATCH_ID.fullmatch(manifest["batch_id"]):
        raise BatchError("invalid manifest batch_id")
    created_at = manifest["created_at"]
    if not isinstance(created_at, str) or not _CREATED_AT.fullmatch(created_at):
        raise BatchError("manifest created_at must be a UTC timestamp")
    try:
        datetime.fromisoformat(created_at)
    except ValueError as exc:
        raise BatchError("invalid manifest created_at") from exc
    if not isinstance(manifest["artifacts"], list) or not manifest["artifacts"]:
        raise BatchError("manifest must declare at least one artifact")
    return manifest, hashlib.sha256(data).hexdigest()


def _read_checksums(directory: Path) -> dict[str, str]:
    data = _read_limited(directory / "SHA256SUMS", MAX_MANIFEST_BYTES).decode("utf-8")
    checksums = {}
    for row in data.splitlines():
        digest, separator, name = row.partition("  ")
        if not separator or not _SHA256.fullmatch(digest) or name in checksums:
            raise BatchError("invalid or duplicate SHA256SUMS entry")
        checksums[_relative_path(name)] = digest
    return checksums


def _entry_path(entry: dict) -> str:
    if not isinstance(entry, dict) or entry.get("kind") not in ("python", "npm"):
        raise BatchError("invalid artifact entry or kind")
    kind = entry["kind"]
    fields = {"kind", "path", "name", "version", "sha256"}
    if kind == "npm":
        fields.add("integrity")
    if set(entry) != fields or any(not isinstance(entry[key], str) for key in fields):
        raise BatchError("invalid manifest artifact fields")
    if not _SHA256.fullmatch(entry["sha256"]):
        raise BatchError("invalid manifest artifact SHA256")
    path = _relative_path(entry["path"])
    if kind == "npm":
        scope, _, _ = entry["name"].rpartition("/")
        filename = npm_filename(entry["name"], entry["version"])
        expected = f"npm/{scope}/{filename}" if scope else f"npm/{filename}"
        if path != expected:
            raise BatchError(f"npm artifact must use its canonical path: {expected!r}")
    elif not path.startswith("python/") or path.count("/") != 1 or not path.endswith(".whl"):
        raise BatchError("Python artifacts must be .whl files directly in python/")
    return path


def _validate_staged(directory: Path, members: _Members, archive_sha256: str | None) -> Batch:
    manifest, manifest_sha256 = _read_manifest(directory)
    checksums = _read_checksums(directory)
    entries = {}
    for entry in manifest["artifacts"]:
        name = _entry_path(entry)
        if name in entries:
            raise BatchError(f"duplicate artifact path in manifest: {name!r}")
        entries[name] = entry
    kinds = {entry["kind"] for entry in entries.values()}
    if manifest["type"] != ("mixed" if len(kinds) > 1 else next(iter(kinds))):
        raise BatchError("manifest batch type does not match artifact kinds")
    expected = entries.keys() | {"manifest.json"}
    files = {name for name, directory in members.paths.items() if not directory}
    if files != expected | {"SHA256SUMS"}:
        raise BatchError(f"missing or unlisted batch files: {sorted(files ^ (expected | {'SHA256SUMS'}))!r}")
    directories = {_parent(name) for name in entries}
    directories |= {_parent(name) for name in directories if "/" in name}
    if members.directories - directories:
        raise BatchError(f"undeclared batch directories: {sorted(members.directories - directories)!r}")
    if checksums.keys() != expected or checksums["manifest.json"] != manifest_sha256:
        raise BatchError("SHA256SUMS entries or manifest.json checksum do not match the batch")

    artifacts = []
    for name, entry in entries.items():
        artifact = inspect_artifact(entry["kind"], directory / name)
        identity = artifact.name, artifact.version, artifact.sha256, artifact.integrity
        declared = entry["name"], entry["version"], entry["sha256"], entry.get("integrity")
        if identity != declared or artifact.sha256 != checksums[name]:
            raise BatchError(f"manifest metadata or checksum mismatch for {name!r}")
        artifacts.append(artifact)
    return Batch(manifest["batch_id"], manifest_sha256, archive_sha256, tuple(artifacts))


def _parent(name: str) -> str:
    return name.rsplit("/", 1)[0]


@contextmanager
def open_batch(source: Path):
    """Validate a batch and expose only private, checked copies of its artifacts."""
    source = Path(source)
    with TemporaryDirectory(prefix="mirrorctl-batch-") as staging:
        directory = Path(staging)
        members = _Members(MAX_BATCH_FILES, MAX_BATCH_BYTES, MAX_BATCH_FILE_BYTES)
        try:
            mode = source.lstat().st_mode
            if stat.S_ISDIR(mode):
                archive_sha256 = None
                _stage_directory(source, directory, members)
            elif stat.S_ISREG(mode):
                with scan_tar(source, _members=members) as (archive_sha256, files):
                    for name, size, stream in files:
                        _stage_file(directory, name, stream, size)
            else:
                raise BatchError("batch input must be a real directory or a regular archive file")
            batch = _validate_staged(directory, members, archive_sha256)
        except (OSError, UnicodeError) as exc:
            raise BatchError(f"cannot read batch input {source.name!r}: {exc}") from exc
        yield batch
