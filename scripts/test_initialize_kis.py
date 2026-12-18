"""Offline integration of the one-time bootstrap, with real Git and Fernet."""
from datetime import datetime, timedelta, timezone
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import initialize_kis as init
import kis_state as state
import publish as p

FLOOR = "2026-12-18T11:48:00+09:00"
KEY, SECRET = "bootstrap-fixture-key", "bootstrap-fixture-secret"


class Bootstrap(unittest.TestCase):
    def setUp(self):
        self.dir = Path(self.enterContext(TemporaryDirectory()))
        self.source, self.data = self.dir/"source", self.dir/"data"
        self.source.mkdir()
        p.git(self.source, "init", "-b", "main")
        file = self.source/"advisor/collect/kis.py"
        file.parent.mkdir(parents=True)
        file.write_text("EXTERNAL_TOKEN_ONLY = True\n")
        p.git(self.source, "add", ".")
        p.git(self.source, "commit", "-m", "cache-only fixture")
        self.pin = p.git(self.source, "rev-parse", "HEAD")
        p.git(self.dir, "init", "--bare", str(self.data))
        # Test real isolated --seal with the local interpreter; skips dependency downloads only.
        def local_runtime(root):
            work = p.runtime(root)
            (work/"home").mkdir(parents=True)
            (work/"venv/bin").mkdir(parents=True)
            (work/"venv/bin/python").symlink_to(sys.executable)
        self.prepare = self.enterContext(patch.object(p, "prepare", side_effect=local_runtime))
        self.enterContext(patch.dict(os.environ, {"KIS_APP_KEY": KEY, "KIS_APP_SECRET": SECRET,
                                                  "SOURCE_READ": "fixture-source-read",
                                                  "DATA_WRITE": "fixture-data-write"}))
        self.noop_issue = self.enterContext(patch.object(state, "request_token", side_effect=AssertionError("provider call")))
        self.never_collect = self.enterContext(patch.object(p, "collect", side_effect=AssertionError("collection")))

    def bootstrap(self, last=FLOOR, pin=None, mode="baseline"):
        path = Path(self.enterContext(TemporaryDirectory(dir=self.dir)))
        init.seed(path, pin or self.pin, "file://" + str(self.source), str(self.data), None, None, last, mode)

    def test_owner_workflow_guard(self):
        env = {"GITHUB_REPOSITORY": p.PROJECT + "-runner", "GITHUB_REF": "refs/heads/main",
               "GITHUB_WORKFLOW_REF": init.WORKFLOW, "GITHUB_EVENT_NAME": "workflow_dispatch",
               "GITHUB_ACTOR": p.OWNER, "GITHUB_TRIGGERING_ACTOR": p.OWNER, "GITHUB_RUN_ATTEMPT": "1",
               "PUBLICATION_MODE": "kis-bootstrap"}
        init.require_dispatch(env)
        for key, rejected in {"GITHUB_REPOSITORY":"fork/project", "GITHUB_REF":"refs/heads/review",
                              "GITHUB_WORKFLOW_REF":"other.yml", "GITHUB_EVENT_NAME":"schedule",
                              "GITHUB_ACTOR":"other", "GITHUB_TRIGGERING_ACTOR":"other", "GITHUB_RUN_ATTEMPT":"2",
                              "PUBLICATION_MODE":"live", "RUNNER_DEBUG":"1"}.items():
            with self.subTest(key=key), self.assertRaises(ValueError):
                init.require_dispatch(dict(env, **{key: rejected}))

    def test_baseline_can_only_create_one_ciphertext_tree(self):
        self.bootstrap()
        self.assertEqual(p.git(self.data, "for-each-ref", "--format=%(refname)", "refs/heads"), p.AUTH_REF)
        self.assertEqual(p.git(self.data, "ls-tree", "--name-only", p.AUTH_REF), p.AUTH_FILE)
        before = p.git(self.data, "rev-parse", p.AUTH_REF)
        self.assertEqual(p.git(self.data, "rev-list", "--count", before), "1")
        enc = p.git(self.data, "show", before+":"+p.AUTH_FILE)
        self.assertNotIn(KEY, enc)
        self.assertNotIn(SECRET, enc)
        doc = state.unseal(enc, KEY, SECRET)
        self.assertEqual(doc["status"],"baseline")
        self.assertNotIn("cache",doc)
        self.assertEqual(state.wait_until(doc).isoformat(), "2026-12-19T02:50:00+00:00")
        self.assertEqual(state.plan(doc,state.BEFORE-state.timedelta(seconds=1)), "blocked")
        with self.assertRaises(ValueError):
            self.bootstrap("2026-12-18T11:49:00+09:00")
        self.assertEqual(p.git(self.data, "rev-parse", p.AUTH_REF), before)
        self.never_collect.assert_not_called()
        self.noop_issue.assert_not_called()

    def test_old_floor_naive_future_and_shell_input_rejected_without_state(self):
        for ts in ("2026-12-18T11:47:59+09:00", "2026-12-18T11:48:00",
                   "2099-12-31T11:48:00+09:00", FLOOR+"; echo x"):
            with self.subTest(ts=ts), self.assertRaises((ValueError, subprocess.CalledProcessError)):
                self.bootstrap(ts)
        self.assertEqual(p.git(self.data, "for-each-ref", "--format=%(refname)", "refs/heads"), "")

    def test_a_later_confirmed_attempt_increases_minimum(self):
        self.bootstrap("2026-12-18T11:54:00+09:00")
        cached = p.git(self.data, "show", p.AUTH_REF+":"+p.AUTH_FILE)
        self.assertEqual(state.wait_until(state.unseal(cached, KEY, SECRET)).isoformat(),
                         "2026-12-19T02:56:00+00:00")

    def test_winning_concurrent_seed_cannot_be_overwritten(self):
        self.bootstrap()
        winner = p.git(self.data,"rev-parse",p.AUTH_REF)
        real_head = p.head
        def race(root, url, branch, token):
            if branch == p.AUTH_BRANCH:
                return ""  # Pretend preflight did not yet see the winning writer.
            return real_head(root,url,branch,token)
        with patch.object(p,"head",side_effect=race), self.assertRaises(subprocess.CalledProcessError):
            self.bootstrap("2026-12-18T11:49:00+09:00")
        self.assertEqual(p.git(self.data, "rev-parse", p.AUTH_REF),winner)

    def test_unapproved_or_moved_source_cannot_seed(self):
        with self.assertRaises(ValueError):
            self.bootstrap(pin="f"*40)
        self.prepare.assert_not_called()
        old = p.head
        remote_calls = []
        def recheck(root, url, branch, token):
            if branch == "main":
                remote_calls.append(branch)
                return self.pin if len(remote_calls) == 1 else "f"*40
            return old(root,url,branch,token)
        with patch.object(p,"head",side_effect=recheck),self.assertRaises(ValueError):
            self.bootstrap()
        self.assertFalse(p.head(self.source,str(self.data),p.AUTH_BRANCH,None))

    def mock_recovery(self, *, at=None):
        at = at or datetime(2026, 12, 18, 4, 30, tzinfo=timezone.utc)
        self.enterContext(patch.object(state, "now", return_value=at))
        real_encode = init.seal_in_venv
        def encode(root, last, mode):
            if mode == "baseline":
                return real_encode(root, last, mode)
            return state.make_recovery_reservation(last, KEY, SECRET)
        self.enterContext(patch.object(init, "seal_in_venv", side_effect=encode))
        self.enterContext(patch.object(p, "helper", side_effect=lambda root, action, blob:
                          state.operate(action, blob, KEY, SECRET)))
        self.noop_issue.side_effect = None
        expiry = at + timedelta(hours=19)
        self.noop_issue.return_value = {"access_token": "fixture-bearer-never-print",
            "access_token_token_expired":expiry.astimezone(state.KST).strftime("%Y-%m-%d %H:%M:%S")}
        return at

    def test_recovery_one_request_and_ready_token_with_daily_wait_not_shortened(self):
        from contextlib import redirect_stdout
        from io import StringIO
        at = self.mock_recovery()
        notes = StringIO()
        with redirect_stdout(notes):
            self.bootstrap(mode="recover")
        self.assertNotIn("fixture-bearer",notes.getvalue())
        self.noop_issue.assert_called_once_with(KEY, SECRET)
        self.assertEqual(p.git(self.data, "rev-list", "--count", p.AUTH_REF), "2")
        ready = state.unseal(p.git(self.data,"show",p.AUTH_REF+":"+p.AUTH_FILE),KEY,SECRET)
        prior = state.unseal(p.git(self.data,"show",p.AUTH_REF+"^:"+p.AUTH_FILE),KEY,SECRET)
        self.assertEqual(prior["status"],"recovery_reserved")
        self.assertEqual(ready["status"],"ready")
        self.assertEqual(state.plan(ready,at),"reuse")
        self.assertEqual(state.plan(ready,at+timedelta(hours=24)),"blocked")
        self.assertEqual(state.plan(ready,at+timedelta(hours=24,minutes=2)),"reserve")
        with self.assertRaises(ValueError):
            self.bootstrap(mode="recover")
        self.noop_issue.assert_called_once()
        self.never_collect.assert_not_called()

    def test_recovery_timeout_and_refusal_permanently_block_retry(self):
        self.mock_recovery()
        self.noop_issue.side_effect = TimeoutError("network")
        with self.assertRaises(TimeoutError):
            self.bootstrap(mode="recover")
        self.assertEqual(p.git(self.data, "rev-list", "--count", p.AUTH_REF), "1")
        reserved = state.unseal(p.git(self.data,"show",p.AUTH_REF+":"+p.AUTH_FILE),KEY,SECRET)
        self.assertEqual(reserved["status"],"recovery_reserved")
        self.assertEqual(state.plan(reserved,state.BEFORE+timedelta(days=3)),"blocked")
        for mode in ("recover","baseline"):
            with self.assertRaises(ValueError):
                self.bootstrap(mode=mode)
        self.noop_issue.assert_called_once()

    def test_recovery_rejection_cannot_erase_private_reservation(self):
        self.mock_recovery()
        self.noop_issue.return_value = {"msg_cd":"fixture broker error"}
        with self.assertRaises(KeyError):
            self.bootstrap(mode="recover")
        self.assertEqual(p.git(self.data, "rev-list", "--count", p.AUTH_REF), "1")
        self.noop_issue.assert_called_once()

    def test_recovery_closed_at_deadline_before_writing_or_contacting_provider(self):
        self.mock_recovery(at=state.RECOVERY_END)
        with self.assertRaises(ValueError):
            self.bootstrap(mode="recover")
        self.assertFalse(p.head(self.source,str(self.data),p.AUTH_BRANCH,None))
        self.noop_issue.assert_not_called()

    def test_recovery_deadline_is_checked_again_before_post(self):
        self.mock_recovery(at=state.RECOVERY_END-timedelta(seconds=1))
        original = p.helper
        with patch.object(p,"helper",side_effect=lambda *args: after_deadline(args,original)):
            def after_deadline(args, callback):
                with patch.object(state,"now",return_value=state.RECOVERY_END):
                    return callback(*args)
            with self.assertRaises(ValueError):
                self.bootstrap(mode="recover")
        self.assertEqual(p.git(self.data, "rev-list", "--count", p.AUTH_REF), "1")
        self.noop_issue.assert_not_called()

    def test_recovery_losing_create_only_race_never_sends_request(self):
        self.bootstrap()
        self.mock_recovery()
        winner = p.git(self.data,"rev-parse",p.AUTH_REF)
        old = p.head
        def race(root,url,branch,token):
            return "" if branch==p.AUTH_BRANCH else old(root,url,branch,token)
        with patch.object(p,"head",side_effect=race),self.assertRaises(subprocess.CalledProcessError):
            self.bootstrap(mode="recover")
        self.assertEqual(p.git(self.data,"rev-parse",p.AUTH_REF),winner)
        self.noop_issue.assert_not_called()

    def test_workflow_no_schedule_or_market_collection(self):
        workflow = (init.HERE.parent/".github/workflows/initialize-kis-state.yml").read_text()
        self.assertIn("run: python -I -B scripts/initialize_kis.py",workflow)
        self.assertNotIn("schedule:",workflow)
        self.assertNotIn("scripts/publish.py",workflow)
        self.assertNotIn("tokenP",workflow)
        self.assertNotIn("upload-artifact",workflow)
