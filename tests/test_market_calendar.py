"""Offline calendar publication tests. Local bare repositories stand in for GitHub; no credentials."""
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from datetime import datetime, timezone
from pathlib import Path

from scripts import market_calendar as c

# Pinned "collector": records what it saw, so tests can check the snapshot and the environment.
COLLECTOR = r'''
import argparse, json, os
from datetime import datetime, timedelta, timezone
p = argparse.ArgumentParser()
for name in ("--out", "--previous", "--candidates", "--candidate-time"):
    p.add_argument(name)
a = p.parse_args()
if os.path.exists("fail"):
    raise SystemExit(3)
prev = json.load(open(a.previous)) if os.path.exists(a.previous) else {}
cand = open(a.candidates).read() if os.path.exists(a.candidates) else None
now = datetime.now(timezone(timedelta(hours=9))).replace(microsecond=0)
doc = {"asof": open("fake_asof").read().strip() if os.path.exists("fake_asof") else now.isoformat(), "from": "2026-11-18", "to": "2027-01-17",
       "items": [{"date": "2026-12-20", "kind": "macro", "title": open("config/events.json").read().strip()}],
       "errors": [], "discovery_status": "file", "sources": {"macro": {"status": "ok", "count": 1}},
       "discovery": {"code": open("advisor/marker").read().strip(), "env": sorted(os.environ),
                     "previous_asof": prev.get("asof"), "candidates": cand, "candidate_time": a.candidate_time,
                     "config": sorted(os.listdir("config"))}}
open(a.out, "w").write(json.dumps(doc))
'''


def commit(repo, files, parents=(), ref=None):
    rows = []
    for path, body in sorted(files.items()):
        blob = c.git(repo, "hash-object", "-w", "--stdin", input=body.encode())
        rows.append((path, blob))
    # nested trees via a temporary index
    env = c.clean_env(GIT_INDEX_FILE=str(Path(repo) / "tmp-index"))
    subprocess.run(["git", "read-tree", "--empty"], cwd=repo, env=env, check=True)
    for path, blob in rows:
        subprocess.run(["git", "update-index", "--add", "--cacheinfo", "100644," + blob + "," + path],
                       cwd=repo, env=env, check=True)
    tree = subprocess.check_output(["git", "write-tree"], cwd=repo, env=env).decode().strip()
    os.unlink(Path(repo) / "tmp-index")
    sha = c.git(repo, "commit-tree", tree, *sum((["-p", p] for p in parents), []), "-m", "fixture")
    if ref:
        c.git(repo, "update-ref", "refs/heads/" + ref, sha)
    return sha


class MarketCalendar(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.source, self.data = self.tmp / "source.git", self.tmp / "data.git"
        for repo in (self.source, self.data):
            c.git(self.tmp, "init", "--bare", "-q", "-b", "main", str(repo))
        code = {"advisor/__init__.py": "", "advisor/events.py": COLLECTOR, c.LOCK: "# lock\n"}
        self.pin = commit(self.source, {**code, "advisor/marker": "pinned", "config/events.json": "pin-data",
                                        "config/old.json": "{}", "etfwatch/data/A.csv": "pin"})
        self.main = commit(self.source, {**code, "advisor/marker": "newer-code", "config/events.json": "main-data",
                                         "config/new.json": "{}", "etfwatch/data/A.csv": "main",
                                         "config/archive/x.json": "{}"}, [self.pin], "main")
        self.candidate = commit(self.source, {"candidates.json": '{"asof": "c1"}\n'}, ref=c.CANDIDATES)
        self.runs = 0

    def calendar(self, dart="dart-key"):
        self.runs += 1
        root = self.tmp / f"run{self.runs}"
        root.mkdir()
        cal = c.Calendar(root, str(self.source), str(self.data), "", "", dart)

        def install():
            if not (root / c.LOCK).is_file():
                raise c.Blocked("lock missing")
            bin_dir = cal.work / "venv" / "bin"
            bin_dir.mkdir(parents=True)
            (bin_dir / "python").symlink_to(sys.executable)
            (cal.work / "home").mkdir(mode=0o700)
        cal.install = install
        return cal

    def published(self, rev=None):
        rev = rev or c.git(self.data, "rev-parse", "refs/heads/" + c.BRANCH)
        return {name: json.loads(c.git(self.data, "show", rev + ":" + name)) for name in c.FILES}

    def test_pinned_code_runs_on_one_data_snapshot(self):
        head = self.calendar().run(self.pin)
        out = self.published()
        self.assertEqual(c.git(self.data, "rev-parse", "refs/heads/" + c.BRANCH), head)
        seen = out["audit.json"]["discovery"]
        self.assertEqual(seen["code"], "pinned")                       # code from the pin
        self.assertEqual(out["events.json"]["items"][0]["title"], "main-data")  # data from main
        # Removed files go; only top-level config JSON is input (config/archive stays out).
        self.assertEqual(seen["config"], ["events.json", "new.json"])
        m = out["manifest.json"]
        self.assertEqual((m["approved_source_sha"], m["data_sha"], m["candidate_sha"], m["previous_commit"]),
                         (self.pin, self.main, self.candidate, None))
        self.assertEqual(out["candidates.json"], {"asof": "c1"})
        self.assertEqual(seen["candidate_time"], m["candidate_committed_at"])
        self.assertNotIn("discovery", out["events.json"])
        # The collector gets the DART key and nothing else secret.
        self.assertIn("DART_API_KEY", seen["env"])
        self.assertFalse({"SOURCE_READ", "DATA_WRITE", "KIS_APP_KEY", "KIS_APP_SECRET"} & set(seen["env"]))
        digest = __import__("hashlib").sha256
        for name in ("events.json", "audit.json", "candidates.json"):
            body = subprocess.check_output(["git", "show", head + ":" + name], cwd=self.data)
            self.assertEqual(m["files"][name], digest(body).hexdigest())

    def test_history_is_kept_and_previous_is_passed_back(self):
        first = self.calendar(dart="").run(self.pin)
        time.sleep(1.1)
        second = self.calendar().run(self.pin)
        self.assertEqual(c.git(self.data, "rev-parse", second + "^"), first)
        out = self.published()
        self.assertEqual(out["manifest.json"]["previous_commit"], first)
        self.assertEqual(out["audit.json"]["discovery"]["previous_asof"],
                         self.published(first)["events.json"]["asof"])
        self.assertNotIn("DART_API_KEY", self.published(first)["audit.json"]["discovery"]["env"])

    def test_branch_changes_during_run_do_not_mix_snapshots(self):
        cal = self.calendar()
        collect = cal.collect

        def racing(*args):
            commit(self.source, {"config/events.json": "later", "advisor/marker": "x"}, [self.main], "main")
            commit(self.source, {"candidates.json": '{"asof": "c2"}\n'}, ref=c.CANDIDATES)
            collect(*args)
        cal.collect = racing
        cal.run(self.pin)
        out = self.published()
        self.assertEqual(out["manifest.json"]["data_sha"], self.main)
        self.assertEqual(out["manifest.json"]["candidate_sha"], self.candidate)
        self.assertEqual(out["events.json"]["items"][0]["title"], "main-data")
        self.assertEqual(out["candidates.json"], {"asof": "c1"})

    def test_pin_must_be_on_main(self):
        stray = commit(self.source, {"advisor/marker": "unreviewed", c.LOCK: "x"}, [self.pin], "feature")
        with self.assertRaisesRegex(c.Blocked, "pin not on main"):
            self.calendar().run(stray)
        self.assertEqual(c.git(self.data, "for-each-ref"), "")

    def test_lock_missing_blocks(self):
        bare = commit(self.source, {"advisor/marker": "no-lock"}, [self.main], "main")
        with self.assertRaisesRegex(c.Blocked, "lock missing"):
            self.calendar().run(bare)

    def test_concurrent_publication_is_not_overwritten(self):
        self.calendar().run(self.pin)
        time.sleep(1.1)
        cal = self.calendar()
        collect = cal.collect

        def racing(*args):
            collect(*args)
            other = commit(self.data, {n: "{}" for n in c.FILES},
                           [c.git(self.data, "rev-parse", "refs/heads/" + c.BRANCH)], c.BRANCH)
            self.other = other
        cal.collect = racing
        with self.assertRaisesRegex(c.Blocked, "push refused"):
            cal.run(self.pin)
        self.assertEqual(c.git(self.data, "rev-parse", "refs/heads/" + c.BRANCH), self.other)

    def test_collector_failure_and_bad_output_publish_nothing(self):
        failing = commit(self.source, {"advisor/__init__.py": "", "advisor/events.py": COLLECTOR,
                                       "advisor/marker": "p", c.LOCK: "x", "fail": "1",
                                       "config/events.json": "d"}, [self.main], "main")
        with self.assertRaisesRegex(c.Blocked, "collector failed"):
            self.calendar().run(failing)
        future = commit(self.source, {"advisor/__init__.py": "", "advisor/events.py": COLLECTOR,
                                      "advisor/marker": "p", c.LOCK: "x", "config/events.json": "d",
                                      "fake_asof": "2030-01-01T00:00:00+09:00"}, [failing], "main")
        with self.assertRaisesRegex(c.Blocked, "invalid output"):
            self.calendar().run(future)
        self.assertEqual(c.git(self.data, "for-each-ref"), "")

    def test_first_run_starts_from_the_private_calendar(self):
        old = {"asof": "2026-12-17T11:20+09:00", "items": []}
        commit(self.source, {"advisor/__init__.py": "", "advisor/events.py": COLLECTOR, "advisor/marker": "p",
                             c.LOCK: "x", "config/events.json": "d", "reports/events.json": json.dumps(old)},
               [self.main], "main")
        first = self.calendar().run(self.pin)
        self.assertEqual(self.published(first)["audit.json"]["discovery"]["previous_asof"], old["asof"])
        time.sleep(1.1)
        second = self.calendar().run(self.pin)  # afterwards only the published branch counts
        self.assertEqual(self.published(second)["audit.json"]["discovery"]["previous_asof"],
                         self.published(first)["events.json"]["asof"])

    def test_no_candidate_branch(self):
        c.git(self.source, "update-ref", "-d", "refs/heads/" + c.CANDIDATES)
        self.calendar().run(self.pin)
        out = self.published()
        self.assertIsNone(out["manifest.json"]["candidate_sha"])
        self.assertIsNone(out["candidates.json"])
        self.assertIsNone(out["audit.json"]["discovery"]["candidates"])

    def test_validate_rejects_non_monotonic_and_unknown_status(self):
        now = datetime.now(timezone.utc)
        doc = {"asof": now.isoformat(), "from": "2026-01-01", "to": "2027-01-01", "items": [], "errors": [],
               "discovery_status": "x", "sources": {"a": {"status": "ok"}}, "discovery": {}}
        c.validate(doc, {}, now)
        with self.assertRaises(ValueError):
            c.validate(doc, {"asof": now.isoformat()}, now)
        with self.assertRaises(ValueError):
            c.validate({**doc, "sources": {"a": {"status": "fine"}}}, {}, now)
        with self.assertRaises(ValueError):
            c.validate({**doc, "items": [{"date": "2030-01-01", "kind": "macro", "title": "t"}]}, {}, now)


if __name__ == "__main__":
    unittest.main()
