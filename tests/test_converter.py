"""Exercise the offline PoC converter through its command line."""

from base64 import b64decode, b64encode
from collections import Counter
import hashlib
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tarfile
from tempfile import TemporaryDirectory
import unittest

from mirrorctl.batch import open_batch
from tests.gateway_fixture import make_wheel, npm_publish_body


PROJECT = Path(__file__).resolve().parents[1]
POC_ROOT = "mirror-test-packages-20260929"
OUTPUT_NAME = "mirror-incremental-poc-20260929.tar.gz"


class ConverterTests(unittest.TestCase):
    def setUp(self):
        self.work = Path(self.enterContext(TemporaryDirectory()))
        self.source = self.work / "input.tar.gz"
        self.output = self.work / "output"
        self.archive = self.output / OUTPUT_NAME
        self.sidecar = self.output / (OUTPUT_NAME + ".sha256")

    def build_poc(self, files, *, checksum_overrides=(), unlisted=(), extra_entries=()):
        checksums = {
            name: hashlib.sha256(data).hexdigest()
            for name, data in files.items()
            if name not in unlisted
        }
        checksums.update(checksum_overrides)
        contents = dict(files)
        contents["manifests/SHA256SUMS"] = "".join(
            f"{sha}  ./{name}\n" for name, sha in sorted(checksums.items())
        ).encode()
        with tarfile.open(self.source, "w:gz") as archive:
            for name, data in contents.items():
                entry = tarfile.TarInfo(f"{POC_ROOT}/{name}")
                entry.size = len(data)
                archive.addfile(entry, io.BytesIO(data))
            for entry in extra_entries:
                archive.addfile(entry)
        self.source.with_name(self.source.name + ".sha256").write_text(
            f"{hashlib.sha256(self.source.read_bytes()).hexdigest()}  {self.source.name}\n"
        )

    def convert(self, output=None):
        return subprocess.run(
            [sys.executable, PROJECT / "scripts/convert_poc.py", "--source", self.source,
             "--output-dir", output or self.output],
            cwd=self.work, capture_output=True, text=True, timeout=30,
        )

    def assert_rejected(self, diagnostic):
        result = self.convert()
        self.assertNotEqual(result.returncode, 0)
        self.assertRegex(result.stderr, diagnostic)
        self.assertFalse(self.archive.exists())
        self.assertFalse(self.sidecar.exists())

    def full_poc(self):
        files = {"scripts/start_pypiserver.sh": f"touch {self.work / 'script-ran'}\n".encode()}
        for n in range(29):
            name = f"wheel{n}"
            make_wheel(self.work, name, "answer = 42\n")
            wheel = f"{name}-1.0.0-py3-none-any.whl"
            files[f"python/wheels/{wheel}"] = (self.work / wheel).read_bytes()
        for n in range(92):
            name = f"@example/npm{n}" if n == 0 else f"npm{n}"
            attachment, = json.loads(npm_publish_body(name, "module.exports = 42;"))["_attachments"].values()
            files[f"npm/tarballs/old-name-{n}.tgz"] = b64decode(attachment["data"])
        self.build_poc(files)
        return files

    def test_converts_all_artifacts_to_repeatable_manifest_and_archive(self):
        files = self.full_poc()
        result = self.convert()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse((self.work / "script-ran").exists())
        with tarfile.open(self.archive) as archive:
            manifest_data = archive.extractfile("manifest.json").read()
            manifest = json.loads(manifest_data)
            self.assertEqual(manifest["schema_version"], 1)
            self.assertEqual(manifest["type"], "mixed")
            artifacts = {item["path"]: item for item in manifest["artifacts"]}
            self.assertEqual(Counter(item["kind"] for item in artifacts.values()), {"python": 29, "npm": 92})
            self.assertEqual(set(archive.getnames()), {"manifest.json", "SHA256SUMS", *artifacts})
            wheel = "python/wheel0-1.0.0-py3-none-any.whl"
            self.assertEqual(archive.extractfile(wheel).read(), files["python/wheels/" + Path(wheel).name])
            npm = "npm/@example/npm0-1.0.0.tgz"
            tarball = files["npm/tarballs/old-name-0.tgz"]
            self.assertEqual(archive.extractfile(npm).read(), tarball)
            self.assertEqual(artifacts[npm]["name"], "@example/npm0")
            self.assertEqual(artifacts[npm]["integrity"], "sha512-" + b64encode(hashlib.sha512(tarball).digest()).decode())
            sums = dict(reversed(line.split("  ", 1)) for line in archive.extractfile("SHA256SUMS").read().decode().splitlines())
            self.assertEqual(set(sums), {"manifest.json", *artifacts})
            for path, digest in sums.items():
                self.assertEqual(digest, hashlib.sha256(archive.extractfile(path).read()).hexdigest())
        original = self.archive.read_bytes()
        self.assertEqual(self.sidecar.read_text(), f"{hashlib.sha256(original).hexdigest()}  {OUTPUT_NAME}\n")
        result = self.convert()
        self.assertEqual(result.returncode, 0, result.stderr)
        other = self.work / "other"
        result = self.convert(other)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual((other / OUTPUT_NAME).read_bytes(), original)
        self.assertEqual((other / self.sidecar.name).read_bytes(), self.sidecar.read_bytes())

    def test_rerun_recovers_usable_outputs_after_interrupted_publish(self):
        self.full_poc()
        crash = """
import os
from pathlib import Path
import runpy
import sys

link = os.link

def interrupted_link(source, destination):
    link(source, destination)
    if Path(destination).name == 'mirror-incremental-poc-20260929.tar.gz':
        os._exit(75)

os.link = interrupted_link
runpy.run_path(sys.argv.pop(1), run_name='__main__')
"""
        interrupted = subprocess.run(
            [sys.executable, "-c", crash, PROJECT / "scripts/convert_poc.py", "--source", self.source,
             "--output-dir", self.output], cwd=self.work, capture_output=True, text=True, timeout=30,
        )
        self.assertEqual(75, interrupted.returncode, interrupted.stderr)
        self.assertEqual(2, self.archive.stat().st_nlink)
        original = self.archive.read_bytes()
        result = self.convert()
        self.assertEqual(0, result.returncode, result.stderr)
        self.assertEqual(self.archive.read_bytes(), original)
        self.assertEqual(1, self.archive.stat().st_nlink)
        self.assertEqual(1, self.sidecar.stat().st_nlink)
        with open_batch(self.archive) as batch:
            self.assertEqual(121, len(batch.artifacts))

    def test_refuses_matching_output_with_an_unrelated_hard_link(self):
        self.full_poc()
        result = self.convert()
        self.assertEqual(0, result.returncode, result.stderr)
        unrelated = self.work / "archive-backup.tar.gz"
        os.link(self.archive, unrelated)
        result = self.convert()
        self.assertNotEqual(result.returncode, 0)
        self.assertRegex(result.stderr, r"(?i)link")
        self.assertTrue(self.archive.samefile(unrelated))

    def test_requires_matching_external_checksum(self):
        self.build_poc({"README.md": b"PoC\n"})
        checksum = self.source.with_name(self.source.name + ".sha256")
        checksum.unlink()
        self.assert_rejected(r"(?i)sha256|checksum")
        checksum.write_text(f"{'0' * 64}  {self.source.name}\n")
        self.assert_rejected(r"(?i)sha256|checksum")

    def test_detects_tampering_of_a_discarded_script(self):
        self.build_poc({"scripts/common.sh": b"changed"}, checksum_overrides={"scripts/common.sh": "0" * 64})
        self.assert_rejected(r"(?i)(sha256|checksum).*common\.sh|common\.sh.*(sha256|checksum)")

    def test_rejects_files_not_in_nested_checksums(self):
        self.build_poc({"README.md": b"PoC", "extra.txt": b"unexpected"}, unlisted={"extra.txt"})
        self.assert_rejected(r"extra\.txt")

    def test_rejects_nested_checksum_entry_without_member(self):
        self.build_poc({"README.md": b"PoC"}, checksum_overrides={"missing.txt": "0" * 64})
        self.assert_rejected(r"missing\.txt")

    def test_rejects_unsafe_member_even_under_discarded_scripts(self):
        link = tarfile.TarInfo(f"{POC_ROOT}/scripts/import_npm.py")
        link.type = tarfile.SYMTYPE
        link.linkname = "../outside"
        self.build_poc({"README.md": b"PoC"}, extra_entries=[link])
        self.assert_rejected(r"(?i)link|unsafe|unsupported")

    def test_rejects_incomplete_batch(self):
        self.build_poc({"README.md": b"PoC\n"})
        self.assert_rejected(r"29.*92")

    def test_refuses_to_publish_over_an_existing_different_output(self):
        self.full_poc()
        self.output.mkdir()
        self.archive.write_bytes(b"existing output")
        result = self.convert()
        self.assertNotEqual(result.returncode, 0)
        self.assertRegex(result.stderr, r"(?i)exist|overwrite")
        self.assertEqual(self.archive.read_bytes(), b"existing output")
        self.assertFalse(self.sidecar.exists())

    def test_refuses_to_use_the_input_archive_as_output(self):
        self.output.mkdir()
        self.source = self.archive
        self.build_poc({"README.md": b"PoC\n"})
        original = self.source.read_bytes()
        result = self.convert()
        self.assertNotEqual(result.returncode, 0)
        self.assertRegex(result.stderr, r"(?i)output.*input|input.*output")
        self.assertEqual(self.source.read_bytes(), original)
