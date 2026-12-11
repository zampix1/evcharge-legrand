"""Exercise the release CLI in disposable Git repositories, including from a source ZIP."""

from hashlib import sha256
import os
from pathlib import Path
import runpy
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch
from zipfile import ZipFile

BUILDER = Path(__file__).resolve().parents[1] / "tools/build_release.py"
TAG = "v0.1.0-beta.2"
SOURCES = ("README.md", "docs/PACKAGE_ALLOWLIST.md", "tools/build_release.py")


class TagTests(unittest.TestCase):
    def test_strict_versions_and_prerelease_flag_without_git(self):
        with patch.object(subprocess, "Popen", side_effect=AssertionError("Git queried during import")):
            parse_tag = runpy.run_path(str(BUILDER))["parse_tag"]
            for tag in ("v0.0.0", "v2.13.4"):
                self.assertIs(parse_tag(tag), False)
            for tag in ("v1.0.0-alpha.1", TAG, "v12.3.4-rc.15"):
                self.assertIs(parse_tag(tag), True)
            for tag in ("", "1.2.3", "V1.2.3", "v1.2", "v01.2.3", "v1.02.3", "v1.2.03",
                        "v1.2.3-beta", "v1.2.3-beta.01", "v1.2.3-rc1", "v1.2.3-preview.2",
                        "v1.2.3+build", "v1.2.3 ", "v1.2.3\n", "../v1.2.3", "dev-example"):
                with self.subTest(tag=tag), self.assertRaises(SystemExit):
                    parse_tag(tag)


@unittest.skipUnless(shutil.which("git"), "release CLI integration requires Git")
class ReleaseTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.repo = self.root / "source"
        self.repo.mkdir()
        # Isolate Git metadata, signing, hooks and identities even inside CI.
        self.env = {k: v for k, v in os.environ.items() if not k.upper().startswith("GIT_")}
        self.env.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull,
                        GIT_AUTHOR_NAME="Example", GIT_COMMITTER_NAME="Example",
                        GIT_AUTHOR_EMAIL="test@example.invalid", GIT_COMMITTER_EMAIL="test@example.invalid",
                        HOME=str(self.root), XDG_CONFIG_HOME=str(self.root))
        self.git("init", "--quiet", "--template=")
        (self.repo / "docs").mkdir()
        (self.repo / "tools").mkdir()
        (self.repo / SOURCES[0]).write_bytes(b"# Sample release\n")
        allowlist = "# Fixture\n\n```text\n" + "\n".join(SOURCES) + "\n```\n"
        (self.repo / SOURCES[1]).write_bytes(allowlist.encode())
        (self.repo / SOURCES[2]).write_bytes(BUILDER.read_bytes().replace(b"\r\n", b"\n"))
        self.git("add", "--", *SOURCES)
        self.git("commit", "-qm", "Fixture")

    def git(self, *args):
        return subprocess.check_output(["git", *args], cwd=self.repo, env=self.env, text=True).strip()

    def build(self, label, *args, success=True):
        folder = self.root / label
        before = {p.name: p.read_bytes() for p in folder.glob("*")}
        result = subprocess.run(
            [sys.executable, "-B", "tools/build_release.py", "--out", str(folder), *args],
            cwd=self.repo, env=self.env, capture_output=True, text=True, timeout=60,
        )
        if success:
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        else:
            self.assertNotEqual(result.returncode, 0, result.stdout)
            self.assertNotIn("Traceback", result.stderr)
            self.assertEqual({p.name: p.read_bytes() for p in folder.glob("*")}, before)
        return folder

    def verify_archive(self, folder, version):
        stem = "evcharge-legrand-" + version
        path = folder / (stem + ".zip")
        self.assertEqual({p.name for p in folder.iterdir()}, {path.name, path.name + ".sha256"})
        data = path.read_bytes()
        sidecar = path.with_suffix(".zip.sha256").read_bytes()
        self.assertEqual(sidecar, f"{sha256(data).hexdigest()}  {path.name}\n".encode())
        with ZipFile(path) as archive:
            self.assertIsNone(archive.testzip())
            self.assertCountEqual(archive.namelist(), [stem + "/" + n for n in (*SOURCES, "SHA256SUMS")])
            manifest = []
            for name in SOURCES:
                content = archive.read(stem + "/" + name)
                self.assertEqual(content, (self.repo / name).read_bytes())
                manifest.append(f"{sha256(content).hexdigest()}  {name}\n")
            self.assertEqual(archive.read(stem + "/SHA256SUMS"), "".join(manifest).encode())
        return data

    def test_annotated_tag_and_default_produce_identical_archives(self):
        self.git("tag", "-a", TAG, "-m", "Example beta")
        (self.repo / "untracked.txt").write_bytes(b"not in Git")
        first = self.verify_archive(self.build("explicit", "--tag", TAG), TAG)
        second = self.verify_archive(self.build("default"), TAG)
        self.assertEqual(first, second)

    def test_untagged_commit_has_own_identifier_and_rejects_old_tag(self):
        self.git("tag", TAG)
        self.git("commit", "--allow-empty", "-qm", "Next change")
        head = self.git("rev-parse", "HEAD")
        self.verify_archive(self.build("dev"), "dev-" + head[:12])
        self.build("old", "--tag", TAG, success=False)

    def test_invalid_missing_and_ambiguous_release_tags(self):
        self.git("tag", "v1.0")
        self.build("invalid", "--tag", "v1.0", success=False)
        self.build("absent", "--tag", TAG, success=False)
        self.git("tag", "v1.0.0")
        self.verify_archive(self.build("stable"), "v1.0.0")
        self.git("tag", TAG)
        self.build("ambiguous", success=False)

    def test_release_notes_use_exactly_one_entry_and_protect_existing_output(self):
        changelog = self.repo / "CHANGELOG.md"
        listing = self.repo / "docs/PACKAGE_ALLOWLIST.md"
        listing.write_bytes(listing.read_bytes().replace(b"README.md\n", b"CHANGELOG.md\nREADME.md\n"))
        flags = ("--tag", TAG, "--release-notes")
        header = f"## {TAG} (sample date)\n"
        body = "### Changes\n\n- Improved monitoring.\n- Added documentation."
        for label, entry in (
            ("missing", ""),
            ("empty", header + "  \n"),
            ("duplicate", header + "One\n" + header + "Two\n"),
            ("valid", header + body + "\n"),
        ):
            with self.subTest(case=label):
                changelog.write_bytes((
                    f"# Changes\n## {TAG}0\nDifferent beta.\n" + entry
                    + "## v0.1.0-beta.1\nPrevious notes.\n"
                ).encode())
                self.git("add", "--", "CHANGELOG.md", "docs/PACKAGE_ALLOWLIST.md")
                self.git("commit", "-qm", "Notes fixture " + label)
                self.git("tag", "-f", TAG)
                folder = self.build(label, *flags, success=label == "valid")
        self.build("no-explicit-tag", "--release-notes", success=False)
        archive = folder / f"evcharge-legrand-{TAG}.zip"
        notes = (folder / "release-notes.md").read_text(encoding="utf-8")
        self.assertIn(body, notes)
        self.assertNotIn("Different beta.", notes)
        self.assertNotIn("Previous notes.", notes)
        self.assertIn("Commit: " + self.git("rev-parse", "HEAD"), notes)
        self.assertIn("SHA-256: " + sha256(archive.read_bytes()).hexdigest(), notes)
        self.assertIn(archive.name + ".sha256", notes)
        occupied = self.root / "occupied"
        occupied.mkdir()
        (occupied / "release-notes.md").write_bytes(b"Keep existing content\n")
        self.build("occupied", *flags, success=False)

    def test_dirty_and_unreviewed_tracked_files_are_rejected(self):
        (self.repo / "README.md").write_bytes(b"dirty\n")
        self.build("dirty", success=False)
        self.git("add", "--", "README.md")
        self.build("staged", success=False)
        (self.repo / "extra.md").write_bytes(b"unreviewed\n")
        self.git("add", "--", "extra.md")
        self.git("commit", "-qm", "Tracked file omitted from list")
        self.build("drift", success=False)


if __name__ == "__main__":
    unittest.main()
