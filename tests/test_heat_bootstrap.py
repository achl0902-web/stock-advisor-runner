"""Offline publication regression tests. No credentials or external remotes."""
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from scripts import publish as p


class HeatBootstrap(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        with patch.object(p, "private_url", return_value=str(root / "data.git")):
            self.pub = p.Publisher(root, "", "")
        p.git(root, "init", "-q")
        for path in (self.pub.data, self.pub.stage):
            p.git(root, "init", "--bare", "-q", str(path))
        self.docs = {"kr": {"market": "KR"}, "us": {"market": "US"},
                     "universe": {"built_at": "2025-01-01T00:00:00Z"}}
        self.write(self.pub.data)
        self.calls = []
        self.pub.collect = self.collect

    def write(self, repo):
        rows = []
        for key, doc in self.docs.items():
            blob = p.git(repo, "hash-object", "-w", "--stdin", input=json.dumps(doc).encode())
            rows.append(f"100644 blob {blob}\t{p.MAPS[key]}\n")
        tree = p.git(repo, "mktree", input="".join(rows).encode())
        commit = p.git(repo, "commit-tree", tree, "-m", "fixture")
        p.git(repo, "update-ref", "refs/heads/" + p.HEAT, commit)

    def collect(self, key):
        self.calls.append(key)
        doc = self.docs[key]
        doc.update(indexes={"index": {"members": ["X"]}}, securities={"X": {}})
        if key == "universe":
            doc.update(schema=1, built_at="2025-01-02T00:00:00Z")
        else:
            doc.update(schema=3, trade_date="2025-01-02", session="closed",
                       collected_from="2025-01-02T00:01:00Z", collected_at="2025-01-02T00:02:00Z")
        self.write(self.pub.stage)

    def test_bootstrap_then_both_markets(self):
        for key in ("kr", "us"):
            self.assertEqual(self.pub.publish(key), "published")
        self.assertEqual(self.calls, ["universe", "kr", "us"])
        self.assertEqual(p.read_tree(self.pub.data, p.HEAT, p.HEAT),
                         {p.MAPS[k]: v for k, v in self.docs.items()})

    def test_failed_bootstrap_does_not_publish_market(self):
        old = self.pub.remote_head(p.HEAT)
        self.pub.collect = lambda key: "failed"
        self.assertTrue(self.pub.publish("us").startswith("blocked"))
        self.assertEqual(old, self.pub.remote_head(p.HEAT))

    def test_only_exact_marker_is_replaceable(self):
        self.docs["kr"]["schema"] = 3
        self.write(self.pub.data)
        self.pub.publish("universe")
        old = self.pub.remote_head(p.HEAT)
        with self.assertRaises(KeyError):
            self.pub.publish("kr")
        self.assertEqual(old, self.pub.remote_head(p.HEAT))

    def test_unrelated_file_change_is_rejected(self):
        self.pub.publish("universe")
        old = self.pub.remote_head(p.HEAT)
        self.docs["us"]["extra"] = True
        with self.assertRaises(ValueError):
            self.pub.publish("kr")
        self.assertEqual(old, self.pub.remote_head(p.HEAT))

    def test_existing_timestamp_cannot_be_replayed(self):
        self.pub.publish("us")
        old = self.pub.remote_head(p.HEAT)
        self.docs["us"]["calls"] = 1
        with self.assertRaises(ValueError):
            self.pub.publish("us")
        self.assertEqual(old, self.pub.remote_head(p.HEAT))
