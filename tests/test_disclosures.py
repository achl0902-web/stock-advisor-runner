"""Offline disclosure publication tests. Local bare repositories stand in for GitHub; no credentials."""
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from scripts import disclosures as d
from tests.test_market_calendar import commit

# Fake collector: adds one disclosure and records what it could see.
COLLECTOR = r'''
import json, os, sys
from datetime import datetime, timezone
from pathlib import Path
folder = Path(sys.argv[1])
state = json.loads((folder / "disclosure_state.json").read_text())
mode = Path("advisor/mode").read_text().strip()
if mode == "drop":
    state["310210"]["pending"] = []
state["310210"]["pending"].append({"url": "new", "date": "2026-12-29", "title": "t"})
files = sorted(str(p) for p in Path(".").rglob("*") if p.is_file() and ".git/" not in str(p))
etf = {"checked_at": datetime.now(timezone.utc).isoformat(timespec="minutes"), "events": {}, "files": files, "env": sorted(os.environ)}
(folder / "disclosure_state.json").write_text(json.dumps(state))
(folder / "etf_watch.json").write_text(json.dumps(etf))
(folder / "README.md").write_text("# new\n")
print("310210 private output")
sys.exit("lookup failed" if mode == "partial" else 0)
'''
SEED = {"README.md": "# seed\n", d.STATE: json.dumps({"310210": {"pending": [{"url": "old"}]}}), d.ETF: '{"events": {}}'}


class Disclosures(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.source, self.data = self.tmp / "source.git", self.tmp / "data.git"
        for repo in (self.source, self.data):
            d.git(self.tmp, "init", "--bare", "-q", "-b", "main", str(repo))
        d.git(self.source, "config", "uploadpack.allowFilter", "true")
        d.git(self.source, "config", "uploadpack.allowAnySHA1InWant", "true")
        self.runs = 0

    def watch(self, mode="ok", targets='{"stocks": ["310210"], "holdings": ["0168K0"]}', seed=True):
        commit(self.source, {"advisor/__init__.py": "", "advisor/disclosurewatch.py": COLLECTOR, "advisor/mode": mode,
                             d.calendar.LOCK: "# lock\n", "config/etf.json": "{}", "config/disclosure_targets.json": targets,
                             "config/accounts.json": "SECRET", "reports/x.json": "SECRET", "runs/r/plan.json": "SECRET"}, ref="main")
        if seed:
            self.seed = commit(self.data, SEED, ref="disclosure-watch")
        self.runs += 1
        root = self.tmp / f"run{self.runs}"
        root.mkdir()
        w = d.Disclosures(root, "file://" + str(self.source), str(self.data), "", "", "dart-key")

        def install():
            (w.work / "venv/bin").mkdir(parents=True)
            (w.work / "venv/bin/python").symlink_to(sys.executable)
            (w.work / "home").mkdir(mode=0o700)
        w.install = install
        return w

    def head(self):
        return d.git(self.data, "rev-parse", "refs/heads/disclosure-watch")

    def doc(self, name):
        return json.loads(d.git(self.data, "show", "disclosure-watch:" + name))

    def test_only_code_and_stock_codes_are_downloaded(self):
        w = self.watch()
        self.assertTrue(w.run())
        etf = self.doc(d.ETF)
        self.assertEqual(etf["files"], [d.calendar.LOCK, "advisor/__init__.py", "advisor/disclosurewatch.py",
                                        "advisor/mode", "config/disclosure_targets.json", "config/etf.json"])
        # The account file is not even in the local object store.
        blob = d.git(self.source, "rev-parse", "main:config/accounts.json")
        have = subprocess.check_output(["git", "cat-file", "--batch-all-objects", "--batch-check"], cwd=w.root, text=True)
        self.assertNotIn(blob, have)
        self.assertFalse({"SOURCE_READ", "DATA_WRITE"} & set(etf["env"]))
        self.assertEqual([p["url"] for p in self.doc(d.STATE)["310210"]["pending"]], ["old", "new"])
        self.assertEqual(d.git(self.data, "rev-parse", "disclosure-watch^"), self.seed)

    def test_anything_but_codes_blocks(self):
        for bad in ('{"stocks": ["310210"], "holdings": [], "main": {"qty": 3}}', '{"stocks": ["310210 x 30"], "holdings": []}',
                    '{"stocks": [{"code": "310210"}], "holdings": []}'):
            with self.subTest(bad=bad), self.assertRaisesRegex(d.Blocked, "plain codes"):
                self.watch(targets=bad).run()
            self.assertEqual(self.head(), self.seed)

    def test_partial_lookup_is_published_and_reported(self):
        self.assertFalse(self.watch("partial").run())
        self.assertEqual(len(self.doc(d.STATE)["310210"]["pending"]), 2)

    def test_lost_disclosures_or_missing_state_publish_nothing(self):
        with self.assertRaisesRegex(d.Blocked, "invalid output"):
            self.watch("drop").run()
        self.assertEqual(self.head(), self.seed)
        d.git(self.data, "update-ref", "-d", "refs/heads/disclosure-watch")
        with self.assertRaisesRegex(d.Blocked, "no earlier state"):
            self.watch(seed=False).run()

    def test_concurrent_publication_is_not_overwritten(self):
        w = self.watch()
        collect = w.collect

        def racing(folder):
            self.other = commit(self.data, SEED, [self.seed], "disclosure-watch")
            return collect(folder)
        w.collect = racing
        with self.assertRaisesRegex(d.Blocked, "push refused"):
            w.run()
        self.assertEqual(self.head(), self.other)


if __name__ == "__main__":
    unittest.main()
