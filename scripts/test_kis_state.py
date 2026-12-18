"""Offline tests: all provider calls intercepted; real local Git CAS."""
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import kis_state as k
import publish as p

NOW = datetime(2026, 12, 19, 2, 50, tzinfo=timezone.utc)
KEY, SECRET = "fixture-key", "fixture-secret"


class State(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.object(k, "now", return_value=NOW))
        self.provider = self.enterContext(patch.object(k, "request_token"))
        self.baseline = k.make_baseline("2026-12-18T11:48:00+09:00", KEY, SECRET)
        self.state = k.unseal(self.baseline, KEY, SECRET)

    def test_guard_until_24_hours_and_expiration_and_buffer(self):
        older = NOW - timedelta(hours=25)
        expires = NOW + timedelta(minutes=3)
        ready = dict(self.state, status="ready", last_attempt=older.isoformat(), expires_at=expires.isoformat())
        self.assertEqual(k.plan(ready, NOW), "blocked")
        self.assertEqual(k.plan(ready, expires + timedelta(minutes=1)), "blocked")
        self.assertEqual(k.plan(ready, expires + timedelta(minutes=2)), "reserve")
        self.assertEqual(k.plan(self.state, k.BEFORE - timedelta(seconds=1)), "blocked")
        self.assertEqual(k.plan(self.state, k.BEFORE), "reserve")
        self.provider.assert_not_called()

    def test_issue_with_reservation_and_compatible_ciphertext(self):
        self.provider.return_value = dict(access_token="test bearer only inside keeper",
            access_token_token_expired=(NOW + k.SESSION).astimezone(k.KST).strftime("%Y-%m-%d %H:%M:%S"))
        reserve = k.operate("reserve", self.baseline, KEY, SECRET)["state"]
        got = k.operate("issue", reserve, KEY, SECRET)
        ready = k.unseal(got["state"], KEY, SECRET)
        self.assertEqual(k.operate("plan", got["state"], KEY, SECRET), {"decision":"reuse","cache":got["cache"]})
        self.assertEqual(k.cache_doc(ready["cache"], KEY, SECRET)["token"],
                         self.provider.return_value["access_token"])
        self.assertNotIn(self.provider.return_value["access_token"], repr(got))
        self.provider.assert_called_once_with(KEY, SECRET)

    def test_missing_tampered_wrong_key_never_contacts_provider(self):
        for bad, key, secret in (("",KEY,SECRET), ("abcd",KEY,SECRET),
                                 (self.baseline,"other",SECRET),(self.baseline,KEY,"other-secret")):
            with self.subTest(bad=bad[:4]), self.assertRaises(Exception):
                k.operate("plan",bad,key,secret)
        for state in (self.baseline,k.operate("reserve",self.baseline,KEY,SECRET)["state"]):
            with patch.object(k,"now",return_value=NOW+timedelta(days=2)),self.assertRaises(ValueError):
                k.operate("issue",state,KEY,SECRET)
        self.provider.assert_not_called()

    def test_existing_current_ciphertext_can_be_imported_without_issuing(self):
        import json
        at = NOW-timedelta(minutes=1)
        exp = at+k.SESSION
        encrypted = k.fernet("kis-token:",SECRET).encrypt(json.dumps(
            {"token":"fixture from recovered cache","expires_at":exp.isoformat(),"app_key_hash":k.key_id(KEY)}
        ).encode()).decode()
        imported = k.make_import(at.isoformat(),encrypted,KEY,SECRET)
        self.assertEqual(k.operate("plan",imported,KEY,SECRET),{"decision":"reuse","cache":encrypted})
        self.provider.assert_not_called()

    def test_uncertain_request_keeps_reservation_blocked(self):
        reserve = k.operate("reserve", self.baseline, KEY, SECRET)["state"]
        self.provider.side_effect = TimeoutError("test")
        with self.assertRaises(TimeoutError):
            k.operate("issue", reserve, KEY, SECRET)
        with patch.object(k, "now", return_value=NOW+timedelta(days=2)):
            self.assertEqual(k.operate("plan",reserve,KEY,SECRET),{"decision":"blocked"})
        self.provider.assert_called_once()


class Coordinator(unittest.TestCase):
    def setUp(self):
        self.dir = Path(self.enterContext(TemporaryDirectory()))
        self.stage, self.data = self.dir/"stage", self.dir/"data"
        for name in (self.stage,self.data):
            p.git(self.dir,"init","--bare",str(name))
        self.root = self.dir/"root"
        (self.root/".git").mkdir(parents=True)
        file = self.root/"advisor/collect/kis.py"
        file.parent.mkdir(parents=True)
        file.write_text("EXTERNAL_TOKEN_ONLY = True\n")
        self.enterContext(patch.object(k,"now",return_value=NOW))
        self.baseline = k.make_baseline("2026-12-18T11:48:00+09:00",KEY,SECRET)
        self.provider = self.enterContext(patch.object(k,"request_token"))
        self.enterContext(patch.object(p,"helper",side_effect=lambda root,action,blob:k.operate(action,blob,KEY,SECRET)))

    def seed(self):
        blob = p.git(self.data,"hash-object","-w","--stdin",input=self.baseline.encode("ascii"))
        tree = p.git(self.data,"mktree",input=f"100644 blob {blob}\t{p.AUTH_FILE}\n".encode())
        base = p.git(self.data,"commit-tree",tree,"-m","fixture baseline")
        p.git(self.data,"update-ref",p.AUTH_REF,base)

    def test_missing_state_fails_before_issuer(self):
        with self.assertRaises(p.subprocess.CalledProcessError):
            p.ensure_auth(self.root,self.stage,str(self.data),None)
        self.provider.assert_not_called()

    def test_unmigrated_source_fails_closed(self):
        (self.root/"advisor/collect/kis.py").write_text("EXTERNAL_TOKEN_ONLY = False\n")
        with self.assertRaises(ValueError):
            p.ensure_auth(self.root,self.stage,str(self.data),None)
        self.provider.assert_not_called()

    def test_unconfirmed_save_blocks_all_future_attempts(self):
        self.seed()
        self.provider.return_value = dict(access_token="fixture",
             access_token_token_expired=(NOW+k.SESSION).astimezone(k.KST).strftime("%Y-%m-%d %H:%M:%S"))
        writer = p.write_auth
        def save_failure(*args):
            if p.git(self.data,"rev-list","--count",p.AUTH_REF) == "2":
                raise OSError("lost response")
            return writer(*args)
        with patch.object(p,"write_auth",side_effect=save_failure),self.assertRaises(OSError):
            p.ensure_auth(self.root,self.stage,str(self.data),None)
        self.assertFalse((self.root/".git/advisor-manual/.kis_token.enc").exists())
        with self.assertRaises(ValueError):
            p.ensure_auth(self.root,self.stage,str(self.data),None)
        self.provider.assert_called_once()

    def test_reservation_loser_cannot_attempt_provider(self):
        self.seed()
        old, blob = p.read_auth(self.stage,str(self.data),None)
        first = k.operate("reserve",blob,KEY,SECRET)["state"]
        winner = p.write_auth(self.stage,str(self.data),None,old,first)
        with self.assertRaises(p.subprocess.CalledProcessError):
            p.write_auth(self.stage,str(self.data),None,old,k.operate("reserve",blob,KEY,SECRET)["state"])
        self.assertEqual(p.git(self.data,"rev-parse",p.AUTH_REF),winner)
        with self.assertRaises(ValueError):
            p.ensure_auth(self.root,self.stage,str(self.data),None)
        self.provider.assert_not_called()

    def test_source_change_after_reservation_aborts_before_post(self):
        self.seed()
        inspected = []
        def changed():
            inspected.append(True)
            if len(inspected) == 2:
                raise ValueError("pin changed")
        with self.assertRaises(ValueError):
            p.ensure_auth(self.root,self.stage,str(self.data),None,verify_source=changed)
        self.assertEqual(p.git(self.data,"rev-list","--count",p.AUTH_REF),"2")
        self.provider.assert_not_called()

    def test_second_ephemeral_run_reuses_same_ciphertext(self):
        self.seed()
        self.provider.return_value = dict(access_token="fixture",
             access_token_token_expired=(NOW+k.SESSION).astimezone(k.KST).strftime("%Y-%m-%d %H:%M:%S"))
        p.ensure_auth(self.root,self.stage,str(self.data),None)
        first = (self.root/".git/advisor-manual/.kis_token.enc").read_text()
        other = self.dir/"other"
        p.git(self.dir,"init","--bare",str(other))
        p.ensure_auth(self.root,other,str(self.data),None)
        self.assertEqual((self.root/".git/advisor-manual/.kis_token.enc").read_text(),first)
        self.provider.assert_called_once()
        self.assertEqual(p.git(self.data,"rev-list","--count",p.AUTH_REF),"3")
        self.assertEqual(p.git(self.data,"ls-tree","--name-only",p.AUTH_REF),p.AUTH_FILE)
