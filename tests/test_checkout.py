"""Checkout and dependency setup run in parallel but must end on the checked-out lock file."""
import hashlib
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from scripts import publish as p


class Checkout(unittest.TestCase):
    def run_with(self, early):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        source, root = Path(tmp.name) / "source", Path(tmp.name) / "root"
        source.mkdir()
        root.mkdir()
        p.git(source, "init", "-q", "-b", "main")
        (source / ".github").mkdir()
        (source / ".github/board.lock").write_bytes(b"current\n")
        p.git(source, "add", ".")
        p.git(source, "commit", "-q", "-m", "fixture")
        with patch.object(p, "private_url", return_value=str(source)):
            pub = p.Publisher(root, "", "")
        installed = []
        with patch.object(p, "read_lock", return_value=early), patch.object(pub, "install", installed.append):
            pub.checkout()
        self.assertEqual(pub.pin, p.git(source, "rev-parse", "HEAD"))
        self.assertTrue((pub.work / "venv/bin/python").exists())
        return installed

    def test_same_lock_installs_once(self):
        self.assertEqual(self.run_with(b"current\n"), [b"current\n"])

    def test_moved_lock_is_installed_again(self):
        self.assertEqual(self.run_with(b"older\n"), [b"older\n", b"current\n"])


class WheelCache(unittest.TestCase):
    def install(self, wheels, output, fail_first=False):
        calls = []
        pub = p.Publisher.__new__(p.Publisher)
        pub.work = wheels.parent

        def pip(command, lock, *args):
            calls.append(command)
            if fail_first and len(calls) == 1:
                raise subprocess.CalledProcessError(1, "pip")
            if command == "download":
                self.assertFalse(wheels.exists())
        pub.pip = pip
        with patch.dict("os.environ", WHEEL_CACHE=str(wheels), GITHUB_OUTPUT=str(output)):
            pub.install(b"lock\n")
        self.assertEqual(output.read_text(), "wheels=" + hashlib.sha256(b"lock\n").hexdigest() + "\n")
        return calls

    def test_usable_cache_skips_download_and_bad_cache_is_replaced(self):
        for fail, expected in ((False, ["install"]), (True, ["install", "download", "install"])):
            with self.subTest(fail=fail), tempfile.TemporaryDirectory() as tmp:
                wheels = Path(tmp) / "wheels"
                wheels.mkdir()
                self.assertEqual(self.install(wheels, Path(tmp) / "out", fail), expected)
