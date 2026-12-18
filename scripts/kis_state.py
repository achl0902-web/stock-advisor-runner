"""Private-state codec and one-shot issuer. Only called by the guarded publisher.

The helper has KIS credentials but no GitHub writer token. Its stdout is an internal
pipe, containing ciphertext and strictly validated metadata, never bearer tokens.
"""
import base64
from datetime import datetime, timedelta, timezone
import hashlib
import json
import os
import sys
import urllib.request
from zoneinfo import ZoneInfo

from cryptography.fernet import Fernet

UTC = timezone.utc
KST = ZoneInfo("Asia/Seoul")
BLOCK = timedelta(minutes=2)
BEFORE = datetime(2026, 12, 19, 2, 50, tzinfo=UTC)
RECOVERY_END = datetime(2026, 12, 18, 8, 23, tzinfo=UTC)  # 17:23 KST; strict end.
SESSION = timedelta(hours=24)
MIN_REUSE = timedelta(minutes=30)
MAX_BLOB = 32000
URL = "https://openapi.koreainvestment.com:9443/oauth2/tokenP"


def now():
    return datetime.now(UTC)


def require(ok):
    if not ok:
        raise ValueError("invalid private KIS state")


def timestamp(value):
    dt = datetime.fromisoformat(value)
    require(dt.tzinfo is not None)
    return dt.astimezone(UTC)


def fernet(context, secret):
    return Fernet(base64.urlsafe_b64encode(hashlib.sha256((context + secret).encode()).digest()))


def key_id(key):
    return hashlib.sha256(key.encode()).hexdigest()


def cache_doc(blob, key, secret):
    require(isinstance(blob, str) and 1 < len(blob) < MAX_BLOB)
    doc = json.loads(fernet("kis-token:", secret).decrypt(blob.encode("ascii")))
    require(set(doc) == {"token", "expires_at", "app_key_hash"}
            and doc["app_key_hash"] == key_id(key)
            and isinstance(doc["token"], str) and 0 < len(doc["token"]) < 12000)
    return doc


def state_doc(state, key, secret):
    require(state.get("version") == 1 and state.get("app_key_hash") == key_id(key))
    kind = state["status"]
    common = {"version", "app_key_hash", "status", "last_attempt"}
    require(set(state) == common | ({"cache", "expires_at"} if kind == "ready" else set())
            and kind in ("ready", "reserved", "recovery_reserved", "baseline"))
    require(timestamp(state["last_attempt"]) <= now())
    if kind == "ready":
        expires = timestamp(state["expires_at"])
        require(expires == timestamp(cache_doc(state["cache"], key, secret)["expires_at"])
                and expires > timestamp(state["last_attempt"]))
    return state


def seal(state, key, secret):
    checked = state_doc(state, key, secret)
    return fernet("kis-auth-state:", secret).encrypt(json.dumps(checked).encode()).decode("ascii")


def unseal(blob, key, secret):
    require(isinstance(blob, str) and 0 < len(blob) <= MAX_BLOB)
    clear = fernet("kis-auth-state:", secret).decrypt(blob.encode("ascii"))
    return state_doc(json.loads(clear), key, secret)


def wait_until(state):
    earliest = max(BEFORE, timestamp(state["last_attempt"]) + SESSION + BLOCK)
    if state["status"] == "ready":
        earliest = max(earliest, timestamp(state["expires_at"]) + BLOCK)
    return earliest


def plan(state, at):
    if state["status"] == "ready" and timestamp(state["expires_at"]) - at >= MIN_REUSE:
        return "reuse"
    if state["status"] in ("baseline", "ready") and at >= wait_until(state):
        return "reserve"
    return "blocked"


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def request_token(key, secret):
    req = urllib.request.Request(URL, method="POST", headers={"Content-Type": "application/json"},
        data=json.dumps({"grant_type": "client_credentials", "appkey": key, "appsecret": secret}).encode())
    # Exactly one attempt, no retries or redirects. Any uncertain response keeps the lease.
    with urllib.request.build_opener(NoRedirect).open(req, timeout=15) as response:
        require(response.status == 200)
        return json.loads(response.read(32001))


def operate(action, blob, key, secret):
    require(bool(key and secret))
    state = unseal(blob, key, secret)
    at = now()
    if action == "plan":
        decision = plan(state, at)
        return {"decision": decision, "cache": state["cache"]} if decision == "reuse" else {"decision": decision}
    if action == "reserve":
        require(plan(state, at) == "reserve")
        reserved = {"version": 1, "app_key_hash": key_id(key), "status": "reserved", "last_attempt": at.isoformat()}
        return {"state": seal(reserved, key, secret)}
    require(timedelta(0) <= at - timestamp(state["last_attempt"]) <= BLOCK)
    if action == "recover":
        require(state["status"] == "recovery_reserved" and at < RECOVERY_END)
        min_remaining = timedelta(hours=17)
    else:
        require(action == "issue" and state["status"] == "reserved" and at >= BEFORE)
        min_remaining = timedelta(hours=23)
    body = request_token(key, secret)
    token = body["access_token"]
    require(isinstance(token, str) and 0 < len(token) < 12000)
    expires = datetime.strptime(body["access_token_token_expired"], "%Y-%m-%d %H:%M:%S").replace(tzinfo=KST)
    require(at + min_remaining <= expires <= now() + SESSION + BLOCK)
    cache = fernet("kis-token:", secret).encrypt(json.dumps(
        {"token": token, "app_key_hash": key_id(key), "expires_at": expires.isoformat()}).encode()).decode("ascii")
    ready = dict(state, status="ready", expires_at=expires.isoformat(), cache=cache)
    return {"state": seal(ready, key, secret), "cache": cache}


def make_baseline(last_verified_attempt, key, secret):
    """One-time initial enrollment, never called by a data collection workflow."""
    at = timestamp(last_verified_attempt)
    require(at >= BEFORE - SESSION - BLOCK and at <= now())
    return seal({"version": 1, "app_key_hash": key_id(key), "status": "baseline",
                 "last_attempt": at.isoformat()}, key, secret)


def make_recovery_reservation(last_verified_attempt, key, secret):
    """Date-bounded recovery, enabled only via a deliberately selected owner dispatch."""
    at = now()
    require(BEFORE - SESSION - BLOCK <= timestamp(last_verified_attempt) <= at < RECOVERY_END)
    # Daily cooldown starts from the conservative time of this request/reservation
    # even when the provider returns a previously issued bearer.
    return seal({"version": 1, "app_key_hash": key_id(key), "status": "recovery_reserved",
                 "last_attempt": at.isoformat()}, key, secret)


def make_import(last_verified_attempt, ciphertext, key, secret):
    """One-time import of a verifiably current cache, without any provider call."""
    at = timestamp(last_verified_attempt)
    require(at >= BEFORE - SESSION - BLOCK and at <= now())
    cached = cache_doc(ciphertext, key, secret)
    expires = timestamp(cached["expires_at"])
    require(expires > now() and at < expires <= at + SESSION + BLOCK)
    return seal({"version": 1, "app_key_hash": key_id(key), "status": "ready",
                 "last_attempt": at.isoformat(), "expires_at": expires.isoformat(), "cache": ciphertext},
                key, secret)


def main():
    # The supervisor intercepts helper stderr; the wrapper additionally suppresses raw exceptions.
    action = sys.argv[1]
    key, secret = (os.environ[k] for k in ("KIS_APP_KEY", "KIS_APP_SECRET"))
    blob = sys.stdin.read(MAX_BLOB + 1)
    require(len(blob) <= MAX_BLOB)
    print(json.dumps(operate(action, blob, key, secret)))


if __name__ == "__main__":
    try:
        main()
    except Exception:
        sys.exit("KIS private state or issuance blocked.")
