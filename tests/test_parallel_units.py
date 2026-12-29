"""Units collect at the same time in separate checkouts. Offline: local repositories only."""
import json
import os
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

from scripts import publish as p

UNIVERSE = {"built_at": "2025-01-01T00:00:00Z", "schema": 1}


class ParallelUnits(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        base = Path(tmp.name).resolve()
        self.data, root = base / "data.git", base / "main"
        root.mkdir()
        with patch.object(p, "private_url", return_value=str(self.data)):
            self.pub = p.Publisher(root, "", "")
        p.git(root, "init", "-q")
        (root / "code.txt").write_text("source")
        p.git(root, "add", ".")
        p.git(root, "commit", "-q", "-m", "source")
        self.pub.pin = p.git(root, "rev-parse", "HEAD")
        for path in (self.data, self.pub.stage):
            p.git(root, "init", "--bare", "-q", str(path))
        self.docs = {"kr": {"market": "KR"}, "us": {"market": "US"}, "universe": UNIVERSE}
        self.write(self.data, self.docs)

    def write(self, repo, docs):
        rows = []
        for key, doc in docs.items():
            blob = p.git(repo, "hash-object", "-w", "--stdin", input=json.dumps(doc).encode())
            rows.append(f"100644 blob {blob}\t{p.MAPS[key]}\n")
        tree = p.git(repo, "mktree", input="".join(rows).encode())
        p.git(repo, "update-ref", "refs/heads/" + p.HEAT, p.git(repo, "commit-tree", tree, "-m", "fixture"))

    def fresh(self, key):
        return {"market": key.upper(), "schema": 3, "trade_date": "2025-01-02", "session": "closed",
                "collected_from": "2025-01-02T00:01:00Z", "collected_at": "2025-01-02T00:02:00Z",
                "indexes": {"i": {"members": ["X"]}}, "securities": {"X": {}}}

    def published(self):
        return p.read_tree(self.data, p.HEAT, p.HEAT)

    def test_both_markets_survive_simultaneous_collection(self):
        together, results = threading.Barrier(2, timeout=10), {}

        def run(key):
            unit = self.pub.unit(key)

            def collect(target):
                together.wait()  # both read the same starting point
                self.write(unit.stage, {**self.docs, key: self.fresh(key)})
            unit.collect = collect
            results[key] = unit.publish(key)
        threads = [threading.Thread(target=run, args=(k,)) for k in ("kr", "us")]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(results, {"kr": "published", "us": "published"})
        self.assertEqual(self.published(), {p.MAPS["kr"]: self.fresh("kr"), p.MAPS["us"]: self.fresh("us"),
                                            p.MAPS["universe"]: UNIVERSE})

    def test_changed_membership_during_collection_is_not_overwritten(self):
        unit = self.pub.unit("us")

        def collect(target):
            self.write(self.data, {**self.docs, "universe": {**UNIVERSE, "built_at": "2025-01-02T00:00:00Z"}})
            self.write(unit.stage, {**self.docs, "us": self.fresh("us")})
        unit.collect = collect
        with self.assertRaises(ValueError):
            unit.publish("us")
        self.assertEqual(self.published()[p.MAPS["us"]], {"market": "US"})

    def test_unit_checkout_matches_source(self):
        unit = self.pub.unit("kr")
        self.assertEqual(p.git(unit.root, "rev-parse", "HEAD"), self.pub.pin)
        self.assertEqual(p.git(unit.root, "status", "--porcelain"), "")
        self.assertNotEqual(unit.stage, self.pub.stage)

    def attempts(self, script, limits):
        """Run the real attempt loop with a stand-in for tools.manual."""
        (self.pub.root / "tools").mkdir()
        (self.pub.root / "tools/manual.py").write_text(script)
        python = self.pub.work / "venv/bin/python"
        python.parent.mkdir(parents=True)
        python.symlink_to(sys.executable)
        p.git(self.pub.stage, "fetch", "-q", str(self.data), "refs/heads/*:refs/heads/*")
        env = {k: "x" for k in ("GITHUB_REPOSITORY", "GITHUB_REF", "GITHUB_EVENT_NAME", "GITHUB_ACTIONS",
                                "KIS_APP_KEY", "KIS_APP_SECRET")}
        with patch.dict(os.environ, env), patch.dict(p.TIMEOUT, us=limits):
            return self.pub.collect("us")

    def test_stuck_attempt_is_killed_and_started_again(self):
        script = ("import pathlib, sys, time\nmark = pathlib.Path('ran')\n"
                  "if not mark.exists():\n    mark.touch()\n    time.sleep(60)\n")
        self.assertIsNone(self.attempts(script, (1, 20)))

    def test_timeout_names_the_last_stage_only(self):
        script = ("import sys, time\nprint('단계: daily', file=sys.stderr)\nprint('단계: hourly', file=sys.stderr)\n"
                  "print('secret', file=sys.stderr, flush=True)\ntime.sleep(60)\n")
        self.assertEqual(self.attempts(script, (2,)), "timeout at hourly")
