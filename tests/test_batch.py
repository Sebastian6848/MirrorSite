import base64
import hashlib
import io
import json
import os
from pathlib import Path
import stat
import tarfile
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
import warnings
import zipfile

from mirrorctl import batch
from mirrorctl.batch import BatchError, inspect_artifact, open_batch, scan_tar
from mirrorctl.semver import latest_version, semver_key


CREATED_AT = "2026-12-17T00:00:00Z"


def make_wheel(path, *, changed=None, duplicate=None, symlink=None):
    prefix = "example_pkg-1.2.dist-info"
    files = {
        "example_pkg/__init__.py": b"__version__ = '1.2'\n",
        f"{prefix}/METADATA": b"Metadata-Version: 2.4\nName: Example.Pkg\nVersion: 1.2\n\n",
        f"{prefix}/WHEEL": b"Wheel-Version: 1.0\nRoot-Is-Purelib: true\nTag: py3-none-any\n",
    }
    record = f"{prefix}/RECORD"
    rows = []
    for name, data in files.items():
        digest = base64.urlsafe_b64encode(hashlib.sha256(data).digest()).decode().rstrip("=")
        rows.append(f"{name},sha256={digest},{len(data)}\n")
    files[record] = ("".join(rows) + f"{record},,\n").encode()
    if changed:
        name, data = changed
        files[name] = data
    with zipfile.ZipFile(path, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        for name, data in files.items():
            if name == symlink:
                info = zipfile.ZipInfo(name)
                info.create_system = 3
                info.external_attr = (stat.S_IFLNK | 0o777) << 16
                archive.writestr(info, data)
            else:
                archive.writestr(name, data)
        if duplicate:
            with warnings.catch_warnings():
                warnings.filterwarnings("ignore", message="Duplicate name:")
                archive.writestr(duplicate, files[duplicate])


def add_tar_file(archive, name, data, *, file_type=tarfile.REGTYPE, linkname=""):
    info = tarfile.TarInfo(name)
    info.type = file_type
    info.linkname = linkname
    if file_type == tarfile.REGTYPE:
        info.size = len(data)
        archive.addfile(info, io.BytesIO(data))
    else:
        archive.addfile(info)


def make_npm(path, *, name="@scope/demo", version="2.0.0-alpha.2", extra=None):
    with tarfile.open(path, "w:gz") as archive:
        add_tar_file(archive, "package/package.json", json.dumps({
            "name": name, "version": version, "scripts": {"install": "exit 42"},
        }).encode())
        add_tar_file(archive, "package/index.js", b"module.exports = 1;")
        if extra:
            add_tar_file(archive, extra, b"additional data")


def sha256(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


class BatchTests(unittest.TestCase):
    def setUp(self):
        self.workspace = Path(self.enterContext(TemporaryDirectory()))
        self.source = self.workspace / "batch"
        self.source.mkdir()

    def test_wheel_metadata_tag_expansion_is_bounded_by_filename(self):
        from packaging.tags import parse_tag

        path = self.source / "example_pkg-1.2-py3-none-any.whl"
        metadata = b"Wheel-Version: 1.0\nRoot-Is-Purelib: true\nTag: py3.py2-none-any\n"
        make_wheel(path, changed=("example_pkg-1.2.dist-info/WHEEL", metadata))
        def check_tag(tag, **options):
            self.assertEqual("py3-none-any", tag)
            return parse_tag(tag, **options)

        with patch("packaging.tags.parse_tag", side_effect=check_tag):
            with self.assertRaisesRegex(BatchError, "compatibility tags"):
                inspect_artifact("python", path)

    def write_contract(self, *, kinds=("python", "npm"), manifest_changes=None, entry_changes=None):
        items = []
        if "python" in kinds:
            wheel = self.source / "python/example_pkg-1.2-py3-none-any.whl"
            wheel.parent.mkdir(exist_ok=True)
            if not wheel.exists():
                make_wheel(wheel)
            items.append({
                "kind": "python", "name": "example-pkg", "version": "1.2",
                "path": wheel.relative_to(self.source).as_posix(), "sha256": sha256(wheel),
            })
        if "npm" in kinds:
            npm = self.source / "npm/@scope/demo-2.0.0-alpha.2.tgz"
            npm.parent.mkdir(parents=True, exist_ok=True)
            if not npm.exists():
                make_npm(npm)
            digest = base64.b64encode(hashlib.sha512(npm.read_bytes()).digest()).decode()
            items.append({
                "kind": "npm", "name": "@scope/demo", "version": "2.0.0-alpha.2",
                "path": npm.relative_to(self.source).as_posix(), "sha256": sha256(npm),
                "integrity": f"sha512-{digest}",
            })
        manifest = {
            "schema_version": 1, "batch_id": "demo-batch-1",
            "type": kinds[0] if len(kinds) == 1 else "mixed",
            "created_at": CREATED_AT, "artifacts": items,
        }
        if entry_changes:
            for entry, changes in zip(items, entry_changes):
                entry.update(changes)
        if manifest_changes:
            manifest.update(manifest_changes)
        (self.source / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
        self.write_checksums()
        return manifest

    def write_checksums(self):
        checksums = "".join(
            f"{sha256(path)}  {path.relative_to(self.source).as_posix()}\n"
            for path in sorted(self.source.rglob("*"))
            if path.is_file() and path.name != "SHA256SUMS"
        )
        (self.source / "SHA256SUMS").write_text(checksums, encoding="ascii")

    def archive(self, *, extra_path=None, extra_type=tarfile.REGTYPE):
        result = self.workspace / "incremental.tar.gz"
        with tarfile.open(result, "w:gz") as archive:
            archive.add(self.source, arcname=".")
            if extra_path:
                add_tar_file(archive, extra_path, b"content", file_type=extra_type,
                             linkname="manifest.json")
        return result

    def test_archive_and_directory_yield_identical_trusted_artifacts(self):
        manifest = self.write_contract()
        archive = self.archive()
        archive.with_suffix(".gz.sha256").write_text(
            f"{sha256(archive)}  {archive.name}\n", encoding="ascii",
        )
        with open_batch(archive) as packed, open_batch(self.source) as directory:
            self.assertEqual(packed.batch_id, "demo-batch-1")
            self.assertEqual(packed.manifest_sha256, sha256(self.source / "manifest.json"))
            self.assertEqual(packed.archive_sha256, sha256(archive))
            self.assertIsNone(directory.archive_sha256)
            self.assertEqual(packed.manifest_sha256, directory.manifest_sha256)
            for first, second, expected in zip(packed.artifacts, directory.artifacts,
                                               manifest["artifacts"]):
                self.assertEqual(first.sha256, expected["sha256"])
                self.assertEqual(first.path.read_bytes(), second.path.read_bytes())
                self.assertFalse(first.path.is_relative_to(self.source))
                self.assertFalse(second.path.is_relative_to(self.source))
        self.assertFalse(first.path.exists())
        self.assertFalse(second.path.exists())

    def test_pure_batches_are_accepted(self):
        for kind in ("python", "npm"):
            with self.subTest(kind=kind), TemporaryDirectory() as directory:
                self.source = Path(directory)
                self.write_contract(kinds=(kind,))
                with open_batch(self.source) as validated:
                    self.assertEqual([item.kind for item in validated.artifacts], [kind])

    def test_standard_pax_global_and_per_file_headers_can_coexist(self):
        self.write_contract(kinds=("npm",))
        result = self.workspace / "incremental.tar.gz"
        with tarfile.open(result, "w:gz", format=tarfile.PAX_FORMAT,
                          pax_headers={"comment": "MirrorSite"}) as archive:
            archive.add(self.source, arcname=".")
        with open_batch(result) as validated:
            self.assertEqual(validated.artifacts[0].name, "@scope/demo")

    def test_archive_symlinks_hardlinks_special_files_and_unsafe_paths_are_rejected(self):
        self.write_contract(kinds=("npm",))
        for name, member_type in (
            ("../outside", tarfile.REGTYPE), ("/absolute", tarfile.REGTYPE),
            ("npm/foo/../outside", tarfile.REGTYPE), (r"npm\outside", tarfile.REGTYPE),
            ("npm/link", tarfile.SYMTYPE), ("npm/link", tarfile.LNKTYPE),
            ("npm/fifo", tarfile.FIFOTYPE), ("npm/device", tarfile.CHRTYPE),
            ("manifest.json", tarfile.REGTYPE),
        ):
            with self.subTest(name=name, member_type=member_type):
                with self.assertRaises(BatchError), open_batch(
                    self.archive(extra_path=name, extra_type=member_type)
                ):
                    self.fail("unsafe archive yielded a validated batch")
        self.assertFalse((self.workspace / "outside").exists())

    def test_directory_links_and_special_files_are_rejected(self):
        self.write_contract(kinds=("npm",))
        unexpected = self.source / "unexpected"
        for create in (
            lambda: unexpected.symlink_to(self.workspace),
            lambda: os.link(self.source / "manifest.json", unexpected),
            lambda: os.mkfifo(unexpected),
        ):
            with self.subTest(create=create):
                create()
                with self.assertRaises(BatchError), open_batch(self.source):
                    self.fail("unsafe directory yielded a validated batch")
                unexpected.unlink()

    def test_unlisted_files_and_directories_are_rejected(self):
        self.write_contract(kinds=("npm",))
        unexpected = self.source / "unexpected"
        unexpected.mkdir()
        with self.assertRaises(BatchError), open_batch(self.source):
            self.fail("undeclared directory yielded a validated batch")
        unexpected.rmdir()
        unexpected.write_text("x", encoding="utf-8")
        self.write_checksums()
        with self.assertRaises(BatchError), open_batch(self.archive()):
            self.fail("undeclared but checksummed file yielded a validated batch")

    def test_archive_checksum_is_required_when_requested_and_verified_when_present(self):
        self.write_contract(kinds=("npm",))
        archive = self.archive()
        with self.assertRaises(BatchError), scan_tar(archive, require_checksum=True):
            self.fail("missing archive sidecar accepted")
        archive.with_suffix(".gz.sha256").write_text(
            f"{'0' * 64}  {archive.name}\n", encoding="ascii",
        )
        with self.assertRaises(BatchError), open_batch(archive):
            self.fail("archive with incorrect checksum accepted")

    def test_corrupt_archive_trailer_is_rejected(self):
        self.write_contract(kinds=("npm",))
        archive = self.archive()
        with archive.open("r+b") as handle:
            handle.seek(-8, os.SEEK_END)
            handle.write(b"\0" * 8)
        with self.assertRaises(BatchError), open_batch(archive):
            self.fail("archive with corrupt gzip trailer accepted")

    def test_declared_byte_and_member_count_limits_apply_to_both_inputs(self):
        self.write_contract(kinds=("npm",))
        archive = self.archive()
        for source in (self.source, archive):
            for constant, value in (("MAX_BATCH_FILES", 2), ("MAX_BATCH_BYTES", 200),
                                    ("MAX_BATCH_FILE_BYTES", 120)):
                with self.subTest(source=source.name, constant=constant):
                    with patch.object(batch, constant, value):
                        with self.assertRaises(BatchError), open_batch(source):
                            self.fail("oversized batch accepted")

    def test_checksum_and_manifest_digests_are_each_verified(self):
        manifest = self.write_contract(kinds=("npm",))
        path = self.source / manifest["artifacts"][0]["path"]
        make_npm(path)
        (self.source / "SHA256SUMS").write_text(
            f"{'0' * 64}  manifest.json\n{sha256(path)}  {path.relative_to(self.source)}\n",
            encoding="ascii",
        )
        with self.assertRaises(BatchError), open_batch(self.source):
            self.fail("incorrect manifest digest in SHA256SUMS accepted")
        self.write_contract(kinds=("npm",), entry_changes=[{"sha256": "0" * 64}])
        with self.assertRaises(BatchError), open_batch(self.source):
            self.fail("incorrect package digest in manifest accepted")

    def test_manifest_rejects_forged_npm_integrity_and_identity(self):
        for changes in ({"integrity": "sha512-" + "A" * 86 + "=="},
                        {"name": "@other/demo"}, {"version": "2.0.0-alpha.3"}):
            self.write_contract(kinds=("npm",), entry_changes=[changes])
            with self.subTest(changes=changes):
                with self.assertRaises(BatchError), open_batch(self.source):
                    self.fail("incorrect npm declaration accepted")

    def test_manifest_rejects_invalid_fields_and_source_distributions(self):
        for changes in ({"schema_version": True}, {"batch_id": "../outside"},
                        {"type": "mixed"}, {"created_at": "yesterday"}):
            self.write_contract(kinds=("npm",), manifest_changes=changes)
            with self.subTest(changes=changes):
                with self.assertRaises(BatchError), open_batch(self.source):
                    self.fail("invalid manifest schema accepted")
        wheel = self.source / "python/example.tar.gz"
        wheel.parent.mkdir()
        wheel.write_bytes(b"not a Wheel")
        self.write_contract(kinds=("npm",), manifest_changes={
            "type": "python",
            "artifacts": [{"kind": "python", "name": "example", "version": "1.2",
                           "path": "python/example.tar.gz", "sha256": sha256(wheel)}],
        })
        with self.assertRaisesRegex(BatchError, r"wheel|\.whl"), open_batch(self.source):
            self.fail("Python sdist accepted")

    def test_directory_batch_rejects_duplicate_artifact_entries(self):
        manifest = self.write_contract(kinds=("npm",))
        self.write_contract(kinds=("npm",), manifest_changes={
            "artifacts": manifest["artifacts"] * 2,
        })
        with self.assertRaises(BatchError), open_batch(self.source):
            self.fail("duplicate declaration accepted")


class ArtifactTests(unittest.TestCase):
    def setUp(self):
        self.directory = Path(self.enterContext(TemporaryDirectory()))

    def test_wheel_identity_and_record_are_verified(self):
        wheel = self.directory / "example_pkg-1.2-py3-none-any.whl"
        make_wheel(wheel)
        item = inspect_artifact("python", wheel)
        self.assertEqual((item.name, item.version, item.integrity), ("example-pkg", "1.2", None))
        for altered in (
            ("example_pkg/__init__.py", b"not recorded"),
            ("example_pkg-1.2.dist-info/METADATA", b"Name: other\nVersion: 1.2\n"),
            ("example_pkg-1.2.dist-info/WHEEL", b"Wheel-Version: 1.0\nTag: py2-none-any\n"),
            ("example_pkg-1.2.dist-info/RECORD", b"foo,sha256=bad,9\n"),
        ):
            with self.subTest(altered=altered[0]):
                make_wheel(wheel, changed=altered)
                with self.assertRaises(BatchError):
                    inspect_artifact("python", wheel)

    def test_wheel_rejects_duplicate_paths_and_symlinks(self):
        wheel = self.directory / "example_pkg-1.2-py3-none-any.whl"
        for kwargs in ({"symlink": "example_pkg/__init__.py"},
                       {"duplicate": "example_pkg/__init__.py"},
                       {"changed": ("../hidden", b"extra")}):
            with self.subTest(kwargs=kwargs):
                make_wheel(wheel, **kwargs)
                with self.assertRaises(BatchError):
                    inspect_artifact("python", wheel)

    def test_wheel_rejects_forged_zip_member_count(self):
        wheel = self.directory / "example_pkg-1.2-py3-none-any.whl"
        make_wheel(wheel)
        with wheel.open("r+b") as stream:
            stream.seek(-14, os.SEEK_END)
            stream.write(b"\x01\x00\x01\x00")
        with self.assertRaises(BatchError):
            inspect_artifact("python", wheel)

    def test_npm_tarball_checks_name_version_filename_and_members(self):
        npm = self.directory / "demo-2.0.0-alpha.2.tgz"
        make_npm(npm)
        item = inspect_artifact("npm", npm)
        self.assertEqual((item.name, item.version), ("@scope/demo", "2.0.0-alpha.2"))
        self.assertEqual(item.metadata["scripts"], {"install": "exit 42"})
        original = npm.with_name("demo__2.0.0-alpha.2.tgz")
        npm.rename(original)
        with self.assertRaises(BatchError):
            inspect_artifact("npm", original)
        self.assertEqual(inspect_artifact("npm", original, check_filename=False).name, "@scope/demo")
        for kwargs in ({"name": "@scope/other"}, {"name": "@bad/../demo"},
                       {"version": "02.0.0"}, {"extra": "package/../../outside"},
                       {"extra": "package/package.json"}, {"extra": "outside"}):
            with self.subTest(kwargs=kwargs):
                make_npm(npm, **kwargs)
                with self.assertRaises(BatchError):
                    inspect_artifact("npm", npm)

    def test_npm_compressed_size_limit_applies_before_publish(self):
        npm = self.directory / "demo-2.0.0-alpha.2.tgz"
        make_npm(npm)
        with patch.object(batch, "MAX_NPM_TARBALL_BYTES", 75):
            with self.assertRaises(BatchError):
                inspect_artifact("npm", npm)


class SemVerTests(unittest.TestCase):
    def test_precedence_follows_semver_2_example(self):
        ascending = [
            "1.0.0-alpha", "1.0.0-alpha.1", "1.0.0-alpha.beta",
            "1.0.0-beta", "1.0.0-beta.2", "1.0.0-beta.11", "1.0.0-rc.1", "1.0.0",
        ]
        self.assertEqual(sorted(reversed(ascending), key=semver_key), ascending)
        self.assertEqual(semver_key("1.0.0+build.7"), semver_key("1.0.0+other"))

    def test_latest_prefers_stable_then_precedence(self):
        self.assertEqual(latest_version(["1.0.0", "2.0.0-rc.1", "0.3.0"]), "1.0.0")
        self.assertEqual(latest_version(["2.0.0-beta.9", "2.0.0-beta.10"]), "2.0.0-beta.10")
        self.assertIsNone(latest_version([]))

    def test_strict_version_validation(self):
        for version in ("v1.2.3", "1.2", "1.02.3", "1.2.3-beta.01", "1.2.3-",
                        "1.2.3+", "1.2.3+build.", " 1.2.3", "1.2.3\n", "1.2.３"):
            with self.subTest(version=version), self.assertRaises(ValueError):
                semver_key(version)
