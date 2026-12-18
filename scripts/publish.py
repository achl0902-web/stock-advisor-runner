"""Publish validated JSON trees without exporting source history or logging private output."""
import base64
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import urllib.request

BOARD, HEAT = "board-data", "market-heatmap"
SNAP, WORTH = "market--snapshot.json", "networth--history.json"
MAPS = {"kr": "heatmap-kr.json", "us": "heatmap-us.json", "universe": "universe.json"}
OWNER = "achl0902-web"
PROJECT = OWNER + "/stock-advisor"
SHA = re.compile("[a-f0-9]{40}")


def check(condition):
    if not condition:
        raise ValueError("publication guard failed")


def clean_env():
    return {"PATH": os.environ["PATH"], "LANG": "C.UTF-8", "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": os.devnull, "GIT_TERMINAL_PROMPT": "0",
            "GIT_AUTHOR_NAME": "publisher", "GIT_COMMITTER_NAME": "publisher",
            "GIT_AUTHOR_EMAIL": "publisher@users.noreply.github.com",
            "GIT_COMMITTER_EMAIL": "publisher@users.noreply.github.com"}


def git(root, *args, token=None):
    env = clean_env()
    if token:
        auth = base64.b64encode(("x-access-token:" + token).encode()).decode()
        env.update(GIT_CONFIG_COUNT="1", GIT_CONFIG_KEY_0="http.https://github.com/.extraheader",
                   GIT_CONFIG_VALUE_0="Authorization: Basic " + auth)
    return subprocess.check_output(["git", "-c", "http.followRedirects=false", *args],
                                   cwd=root, env=env, stderr=subprocess.DEVNULL).decode().strip()


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def endpoint(name, token):
    check(name in (PROJECT, PROJECT + "-data") and token)
    req = urllib.request.Request("https://api.github.com/repos/" + name,
                                 headers={"Authorization": "Bearer " + token})
    with urllib.request.build_opener(NoRedirect).open(req, timeout=15) as res:
        info = json.load(res)
    check(info["full_name"] == name and info["private"] is True and not info["archived"]
          and not info["fork"] and info["visibility"] == "private")
    return "https://github.com/" + name + ".git"


def head(root, url, branch, token):
    ref = "refs/heads/" + branch
    line = git(root, "ls-remote", "--refs", url, ref, token=token)
    if not line:
        return ""
    sha, name = line.split()
    check(name == ref and SHA.fullmatch(sha))
    return sha


def inspect_tree(root, rev, branch):
    entries = git(root, "ls-tree", "-z", rev).rstrip("\0").split("\0")
    docs = {}
    for row in entries:
        meta, path = row.split("\t", 1)
        check(meta.startswith("100644 blob "))
        if branch == BOARD:
            check(path in (SNAP, WORTH) or re.fullmatch(r"(bars|barsrecent|hourly|heatbars)--[^/]+\.json", path))
        else:
            check(branch == HEAT and path in MAPS.values())
        doc = json.loads(git(root, "show", rev + ":" + path))
        check(isinstance(doc, dict))
        if path in (SNAP, WORTH, *MAPS.values()):
            docs[path] = doc
    check(set(docs) == ({SNAP, WORTH} if branch == BOARD else set(MAPS.values())))
    return docs


def timestamp(value):
    ts = datetime.fromisoformat(value)
    check(ts.tzinfo is not None and ts <= datetime.now(timezone.utc))
    return ts


def validate(root, old, new, target):
    branch = BOARD if target == "board" else HEAT
    before = inspect_tree(root, old, branch)
    after = inspect_tree(root, new, branch)
    if target == "board":
        snap = after[SNAP]
        check(timestamp(snap["asof"]) > timestamp(before[SNAP]["asof"]))
        check(snap["quality"] == "ok" and not snap["errors"] and not snap["stale_quotes"])
        check(snap["history_source_asof"] == snap["asof"])
        check(timestamp(snap["history_asof"]) >= timestamp(snap["asof"]))
        # The valuation document stores minutes, the board receipt stores seconds.
        worth_at = timestamp(after[WORTH]["asof"])
        check(timestamp(snap["asof"]).replace(second=0, microsecond=0) <= worth_at
              <= timestamp(snap["history_asof"]))
        check(not after[WORTH]["missing"] and after[WORTH]["t"] and after[WORTH]["v"])
    else:
        path = MAPS[target]
        check(git(root, "diff", "--name-only", old, new) == path)
        field = "built_at" if target == "universe" else "collected_at"
        check(timestamp(after[path][field]) > timestamp(before[path][field]))
        if target != "universe":
            check(after[path]["trade_date"] >= before[path]["trade_date"])


def send(root, url, token, changes):
    leases, specs, expected = [], [], {}
    for branch, (previous, rev) in changes.items():
        check(branch in (BOARD, HEAT))
        inspect_tree(root, rev, branch)
        tree = git(root, "rev-parse", rev + "^{tree}")
        # A fresh root intentionally carries no previous or private source commits.
        oid = git(root, "commit-tree", tree, "-m", "Validated " + branch)
        ref = "refs/heads/" + branch
        leases.append("--force-with-lease=" + ref + ":" + previous)
        specs.append(oid + ":" + ref)
        expected[branch] = oid
    check(specs)
    git(root, "push", "--atomic", *leases, url, *specs, token=token)
    for branch, oid in expected.items():
        check(head(root, url, branch, token) == oid)


BUNDLE = ("board", "kr", "us")


def runtime(root):
    # Inside the private checkout's .git: not tracked, uploaded or reused across jobs.
    return root / ".git" / "collection-runtime"


def prepare(root):
    work = runtime(root)
    (work / "home").mkdir(mode=0o700, parents=True)
    venv = work / "venv"
    env = dict(clean_env(), HOME=str(work / "home"), TZ="Asia/Seoul")
    for args in ([sys.executable, "-m", "venv", str(venv)],
                 [str(venv / "bin/python"), "-m", "pip", "install", "--disable-pip-version-check",
                  "--no-cache-dir", "--only-binary=:all:", "--require-hashes", "-r", ".github/board.lock"]):
        subprocess.run(args, cwd=root, env=env, check=True, stdout=subprocess.DEVNULL,
                       stderr=subprocess.DEVNULL, stdin=subprocess.DEVNULL, timeout=180)


def collect(root, target, pin):
    work = runtime(root)
    env = dict(clean_env(), ADVISOR_STAGE_SHA=pin, HOME=str(work / "home"), TZ="Asia/Seoul")
    for key in ("KIS_APP_KEY", "KIS_APP_SECRET", "GITHUB_REPOSITORY", "GITHUB_REF",
                "GITHUB_EVENT_NAME", "GITHUB_ACTIONS"):
        env[key] = os.environ[key]
    # All three children use the pinned manual runner's private, encrypted token cache.
    # Bound an individual source stall. Kill descendants before moving to the next stage.
    import signal
    with subprocess.Popen([str(work / "venv/bin/python"), "-B", "-m", "tools.manual", target, "--publish"],
                          cwd=root, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                          stderr=subprocess.DEVNULL, start_new_session=True) as child:
        try:
            check(child.wait(timeout={"board": 540, "kr": 180, "us": 840, "universe": 540}[target]) == 0)
        except subprocess.TimeoutExpired:
            try:
                os.killpg(child.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            child.wait()
            raise


def publish_one(root, stage, target, pin, source, data, reader, writer):
    branch = BOARD if target == "board" else HEAT
    ref = "refs/heads/" + branch
    # Re-seed from the latest destination, even after a sibling mutated only local staging.
    # Export uses orphan roots, so a fast-forward fetch would reject a valid published sibling.
    git(stage, "fetch", "--no-tags", data, "+" + ref + ":" + ref, token=writer)
    old = git(stage, "rev-parse", ref)
    inspect_tree(stage, old, branch)
    collect(root, target, pin)
    new = git(stage, "rev-parse", ref)
    check(head(root, source, "main", reader) == pin)
    if new == old:
        check(target in ("kr", "us") and head(root, data, branch, writer) == old)
        return "unchanged"
    validate(stage, old, new, target)
    send(stage, data, writer, {branch: (old, new)})
    return "published"


def execute(root, target, pin, source, data, reader, writer):
    check(target in ("bootstrap", "board", "refresh", *MAPS) and SHA.fullmatch(pin))
    git(root, "init", "-q", "-b", "main")
    git(root, "remote", "add", "origin", source)
    check(head(root, source, "main", reader) == pin)
    if target == "bootstrap":
        changes = {}
        for branch in (BOARD, HEAT):
            check(not head(root, data, branch, writer))
            git(root, "fetch", "--no-tags", "origin", "refs/heads/" + branch, token=reader)
            changes[branch] = ("", git(root, "rev-parse", "FETCH_HEAD"))
        for branch, (_, rev) in changes.items():
            check(head(root, source, branch, reader) == rev)
        send(root, data, writer, changes)
        return
    git(root, "fetch", "--no-tags", "origin", "refs/heads/main", token=reader)
    check(git(root, "rev-parse", "FETCH_HEAD") == pin)
    git(root, "checkout", "--detach", pin)
    stage = root / ".git/publication.git"
    git(root, "init", "--bare", str(stage))
    prepare(root)
    if target != "refresh":
        return publish_one(root, stage, target, pin, source, data, reader, writer)
    statuses = []
    for child_target in BUNDLE:
        # A changed source pin invalidates the entire run, not just a single dataset.
        check(head(root, source, "main", reader) == pin)
        try:
            status = publish_one(root, stage, child_target, pin, source, data, reader, writer)
        except Exception:
            status = "blocked"  # Never emit exception strings, provider output or private paths.
        print(child_target + ": " + status, flush=True)
        statuses.append(status)
    check("blocked" not in statuses)


def main(target):
    os.umask(0o077)
    e = os.environ
    check(e["GITHUB_REPOSITORY"] == PROJECT + "-runner" and e["GITHUB_REF"] == "refs/heads/main")
    check(e["GITHUB_EVENT_NAME"] in ("workflow_dispatch", "schedule"))
    check(e["GITHUB_ACTOR"] == OWNER and e["GITHUB_TRIGGERING_ACTOR"] == OWNER)
    check(e["GITHUB_RUN_ATTEMPT"] == "1" and e.get("RUNNER_DEBUG", "0") == "0")
    check(target != "refresh" or e["GITHUB_EVENT_NAME"] == "workflow_dispatch")
    reader, writer = e["SOURCE_READ"], e["DATA_WRITE"]
    check(reader and writer and reader != writer)
    source = endpoint(PROJECT, reader)
    data = endpoint(PROJECT + "-data", writer)
    with tempfile.TemporaryDirectory() as tmp:
        execute(Path(tmp), target, e["APPROVED_SHA"], source, data, reader, writer)


if __name__ == "__main__":
    try:
        main(sys.argv[1])
    except Exception:
        sys.exit("Publication failed. Check release, credentials, dependencies and data quality privately.")
    print("Publication checks completed.")
