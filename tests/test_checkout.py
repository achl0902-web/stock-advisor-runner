"""Checkout and dependency setup run in parallel but must end on the checked-out lock file."""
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
        with patch.object(p, "read_lock", return_value=early), patch.object(pub, "install", installed.append), \
                patch.object(pub, "install_tool"):
            pub.checkout()
        self.assertEqual(pub.pin, p.git(source, "rev-parse", "HEAD"))
        self.assertTrue((pub.work / "venv/bin/python").exists())
        return installed

    def test_same_lock_installs_once(self):
        self.assertEqual(self.run_with(b"current\n"), [b"current\n"])

    def test_moved_lock_is_installed_again(self):
        self.assertEqual(self.run_with(b"older\n"), [b"older\n", b"current\n"])
