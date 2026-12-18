import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import review
from publish import Publisher, git


class Schema(unittest.TestCase):
    def test_prepare_and_bad_inputs(self):
        doc = dict(version=1, step="prepare", query="SPY", market="US",
                   account="main", intent={"type":"정기 적립"})
        self.assertEqual(review.request(doc), doc)
        for extra in ({"command":"uname"}, {"query":"--new"}, {"account":"../"}, {"market":"bad"}):
            with self.assertRaises(ValueError):
                review.request({**doc, **extra})

    def test_steps(self):
        sha = "0" * 40
        d = dict(version=1, step="analysis", previous=sha, input={"1":{}})
        self.assertEqual(review.request(d), d)
        for change in ({"previous":"main"}, {"input":{"4":{}}}, {"input":{"1":"shell"}}):
            with self.assertRaises(ValueError):
                review.request({**d, **change})

    def test_output_modes(self):
        self.assertEqual(review.mode('done requests/f.json\n{\n "mode": "verify"\n}'), 'verify')
        self.assertEqual(review.mode('{\n "mode": "tiebreak"\n}'), 'tiebreak')
        with self.assertRaises(ValueError):
            review.mode('fake success')


class Mailbox(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.dict(os.environ, {"KIS_APP_SECRET":"test-fixture-signing-key"}))
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        self.remote = root / "private.git"
        git(root, "init", "--bare", str(self.remote))
        p = Publisher.__new__(Publisher)
        p.root = root / "work"
        p.root.mkdir()
        git(p.root, "init", "-b", "main")
        p.stage = p.root / ".git/stage.git"
        git(p.root, "init", "--bare", str(p.stage))
        p.data, p.writer = str(self.remote), None
        self.pub = p
        self.job = "1" * 32
        self.inref = review.IN + self.job
        self.outref = review.OUT + self.job

    def test_roundtrip_and_collision(self):
        p = self.pub
        a = review.send(p, self.inref, "", {"request.json": b'{}\n'})
        job, req, prior, files = review.scan(p)
        self.assertEqual((job, req, prior, files), (self.job, a, "", {}))
        self.assertEqual(review.receive(p,self.inref,a), {"request.json":b'{}\n'})
        m = {"request": a, "state":"waiting"}
        payload = {"run/input_analysis_1.md": b'hello\n\n'}
        payload["manifest.json"] = review.seal(payload, m)
        old = review.send(p, self.outref, "", payload)
        self.assertIsNone(review.scan(p))
        b = review.send(p, self.inref, a, {"request.json":b'{"step":"analysis"}'})
        job, req, prior, files = review.scan(p)
        self.assertEqual((job,req,prior),(self.job,b,old))
        self.assertEqual(files["run/input_analysis_1.md"],b'hello\n\n')
        review.send(p,self.outref,old,{"manifest.json":review.seal({}, {"request":b})})
        with self.assertRaises(Exception):
            review.send(p,self.outref,old,{"manifest.json":b'{}'})
        self.assertIsNone(review.scan(p))

    def test_tamper(self):
        files = {"run/input_analysis_1.md":b"original"}
        files["manifest.json"] = review.seal(files, {"request":"0"*40})
        review.unseal(files)
        files["run/input_analysis_1.md"] = b"changed"
        with self.assertRaises(ValueError):
            review.unseal(files)

    def test_path_rejection_and_limit(self):
        for name in ("../x", "run/../secret", "a b"):
            with self.assertRaises(ValueError):
                review.send(self.pub,self.inref,"",{name:b'x'})
        with patch.object(review, "MAX_FILE", 1):
            with self.assertRaises(ValueError):
                review.send(self.pub,self.inref,"",{"request.json":b'{}'})

    def test_restore_tracks_only_run(self):
        p = self.pub
        p.pin = "a"*40
        m={"source":p.pin,"run":"20261218-1500-SPY"}
        self.assertEqual(review.restore(p, {"request.json":b'{}',"run/brief.json":b'{}'},m),m["run"])
        with self.assertRaises(ValueError):
            review.restore(p,{"run/brief.json":b'{}'},m)
        with self.assertRaises(ValueError):
            review.restore(p,{"config/accounts.json":b'{}'},m)
        with self.assertRaises(ValueError):
            review.restore(p,{},{"source":"b"*40,"run":m["run"]})


if __name__ == "__main__":
    unittest.main()
