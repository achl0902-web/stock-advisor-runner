import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import publish as p

OLD = "2025-01-01T01:02:03+00:00"
NOW = "2025-01-02T01:02:03+00:00"


def snapshot(stamp):
    return {"asof": stamp, "history_asof": stamp, "history_source_asof": stamp,
            "quality": "ok", "errors": [], "stale_quotes": []}


def worth(stamp):
    return {"asof": stamp[:16]+"+00:00", "t": ["day"], "v": {"fixture": [1]}, "missing": []}


def heat(stamp):
    return {"collected_at": stamp, "trade_date": stamp[:10]}


class Publication(unittest.TestCase):
    def setUp(self):
        self.dir = Path(self.enterContext(TemporaryDirectory()))
        self.src, self.data = self.dir/"src", self.dir/"data"
        self.src.mkdir()
        p.git(self.src, "init", "-b", "main")
        p.git(self.dir, "init", "--bare", str(self.data))
        (self.src / "private.txt").write_text("fixture")
        p.git(self.src, "add", ".")
        p.git(self.src, "commit", "-m", "fixture")
        self.pin = p.git(self.src, "rev-parse", "HEAD")
        for branch, files in [(p.BOARD, {p.SNAP:snapshot(OLD), p.WORTH:worth(OLD), "bars--A.json":{}}),
                              (p.HEAT, {p.MAPS[k]:heat(OLD) for k in p.MAPS})]:
            p.git(self.src, "switch", "--orphan", branch)
            for name, doc in files.items():
                (self.src / name).write_text(json.dumps(doc))
            p.git(self.src, "add", ".")
            p.git(self.src, "commit", "-m", "fixture")
        p.git(self.src, "switch", "main")
        self.call("bootstrap")

    def call(self, target, pin=None):
        root = Path(self.enterContext(TemporaryDirectory(dir=self.dir)))
        p.execute(root, target, pin or self.pin, str(self.src), str(self.data), None, None)

    def update(self, root, target, pin):
        branch = p.BOARD if target == "board" else p.HEAT
        stage = root/".git/publication.git"
        work = root/".git"/"output"
        p.git(root, "clone", "-b", branch, str(stage), str(work))
        changes = {p.SNAP:snapshot(NOW), p.WORTH:worth(NOW)} if branch == p.BOARD else {p.MAPS[target]:heat(NOW)}
        for path, doc in changes.items():
            (work / path).write_text(json.dumps(doc))
        p.git(work, "commit", "-am", "updated")
        p.git(work, "push", "origin", branch)

    def test_seed_is_exact_once_and_excludes_main(self):
        for branch in (p.BOARD, p.HEAT):
            self.assertEqual(p.git(self.src, "rev-parse", branch+"^{tree}"),
                             p.git(self.data, "rev-parse", branch+"^{tree}"))
        self.assertEqual(p.git(self.data, "branch", "--list", "main"), "")
        with self.assertRaises(ValueError):
            self.call("bootstrap")

    def test_roundtrip_and_no_source_changes(self):
        with patch.object(p, "collect", self.update):
            for target in ("board", "kr", "us"):
                self.call(target)
        self.assertEqual(p.inspect_tree(self.data, p.BOARD, p.BOARD)[p.SNAP]["asof"], NOW)
        self.assertEqual(p.inspect_tree(self.src, p.BOARD, p.BOARD)[p.SNAP]["asof"], OLD)
        for key in ("kr","us"):
            self.assertEqual(p.inspect_tree(self.data, p.HEAT, p.HEAT)[p.MAPS[key]], heat(NOW))
        self.assertEqual(p.git(self.data, "rev-list", "--count", p.BOARD), "1")

    def test_wrong_source_or_target_denied(self):
        for target, pin in [("board","0"*40), ("../other",self.pin)]:
            with self.assertRaises(ValueError):
                self.call(target, pin)

    def test_older_board_rejected(self):
        with patch.object(p, "collect", self.update):
            self.call("board")
        with self.assertRaises(ValueError):
            self.call("bootstrap")
        base = p.git(self.data, "rev-parse", p.BOARD)
        p.git(self.data, "fetch", str(self.src), p.BOARD)
        with self.assertRaises(ValueError):
            p.validate(self.data, base, "FETCH_HEAD", "board")

    def test_competing_update_rejected(self):
        def collision(*args):
            self.update(*args)
            tree = p.git(self.data,"rev-parse",p.BOARD+"^{tree}")
            self.other = p.git(self.data,"commit-tree",tree,"-m","concurrent")
            p.git(self.data, "update-ref", "refs/heads/"+p.BOARD, self.other)
        with patch.object(p, "collect", collision), self.assertRaises(p.subprocess.CalledProcessError):
            self.call("board")
        self.assertEqual(p.git(self.data,"rev-parse",p.BOARD),self.other)

    def test_disallow_code_tree(self):
        with self.assertRaises(ValueError):
            p.inspect_tree(self.src, self.pin, p.BOARD)

    def test_credentials_do_not_reach_collector(self):
        with patch.dict(os.environ, dict.fromkeys(("SOURCE_READ","DATA_WRITE","GITHUB_TOKEN"), "dummy")):
            self.assertFalse(set(p.clean_env()) & {"SOURCE_READ","DATA_WRITE","GITHUB_TOKEN"})

    def test_public_destination_denied(self):
        with patch.object(p.urllib.request,"build_opener") as opener:
            from io import BytesIO
            opener.return_value.open.return_value = BytesIO(json.dumps(
                {"full_name": p.PROJECT+"-data","private":False}).encode())
            with self.assertRaises(ValueError):
                p.endpoint(p.PROJECT+"-data","fixture")
