"""Collect with the private stock-advisor code and publish JSON trees to stock-advisor-data.

Only this process holds the GitHub tokens. The private collector runs as a child with the
KIS key pair alone and writes into a local bare repository; this process validates the
result and pushes a history-less commit to the private data repository with a lease.
The public log shows the target and a status word, never collector output.
"""
import base64
from concurrent.futures import ThreadPoolExecutor, as_completed
from contextlib import nullcontext
import copy
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import signal
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request

OWNER = "achl0902-web"
SOURCE = OWNER + "/stock-advisor"
DATA = SOURCE + "-data"
BOARD, HEAT, AUTH = "board-data", "market-heatmap", "kis-auth-state"
SNAP, WORTH = "market--snapshot.json", "networth--history.json"
MAPS = {"kr": "heatmap-kr.json", "us": "heatmap-us.json", "universe": "universe.json"}
TARGETS = {"refresh": ("board", "kr", "us"), "board": ("board",), "kr": ("kr",), "us": ("us",),
           "universe": ("universe",), "token": ()}  # token: renew the shared KIS token only
# Seconds per attempt. A board run normally takes 15-25 s; a longer one is waiting on a data source that stopped
# answering, so it is killed early and started once more.
TIMEOUT = {"board": (45, 120), "kr": (60, 60), "us": (75, 75), "universe": (540,)}
STAGE = re.compile("단계: ([a-z_]+)")
SHA = re.compile("[a-f0-9]{40}")
BLOB = re.compile(r"[A-Za-z0-9_-]+={0,2}")
HERE = Path(__file__).resolve().parent


def check(condition):
    if not condition:
        raise ValueError("publication guard failed")


def clean_env(**extra):
    return {"PATH": os.environ["PATH"], "LANG": "C.UTF-8", "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": os.devnull, "GIT_TERMINAL_PROMPT": "0",
            "GIT_AUTHOR_NAME": "publisher", "GIT_COMMITTER_NAME": "publisher",
            "GIT_AUTHOR_EMAIL": "publisher@users.noreply.github.com",
            "GIT_COMMITTER_EMAIL": "publisher@users.noreply.github.com", **extra}


def git(cwd, *args, token=None, input=None):
    env = clean_env()
    if token:
        auth = base64.b64encode(("x-access-token:" + token).encode()).decode()
        env.update(GIT_CONFIG_COUNT="1", GIT_CONFIG_KEY_0="http.https://github.com/.extraheader",
                   GIT_CONFIG_VALUE_0="Authorization: Basic " + auth)
    return subprocess.check_output(["git", "-c", "http.followRedirects=false", *args], cwd=cwd, env=env,
                                   input=input, stderr=subprocess.DEVNULL).decode().strip()


def private_url(name, token):
    """Refuse to read from or write to a repository that is not private."""
    req = urllib.request.Request("https://api.github.com/repos/" + name,
                                 headers={"Authorization": "Bearer " + token})
    with urllib.request.urlopen(req, timeout=15) as res:
        info = json.load(res)
    check(info["full_name"] == name and info["private"] is True and not info["archived"])
    return "https://github.com/" + name + ".git"


def read_lock(token):
    req = urllib.request.Request("https://api.github.com/repos/" + SOURCE + "/contents/.github/board.lock?ref=main",
                                 headers={"Authorization": "Bearer " + token, "Accept": "application/vnd.github.raw+json"})
    with urllib.request.urlopen(req, timeout=15) as res:
        return res.read()


class Publisher:
    def __init__(self, root, reader, writer):
        self.root = root
        with ThreadPoolExecutor(2) as pool:
            source, data = pool.submit(private_url, SOURCE, reader), pool.submit(private_url, DATA, writer)
            self.source, self.data = source.result(), data.result()
        self.reader, self.writer = reader, writer
        self.stage = root / ".git" / "publication.git"  # tools.publication pushes here
        self.work = root / ".git" / "collection-runtime"
        self.pace = root / ".git" / "kis-pace"  # one KIS call schedule for all units: the limit is per app key
        self.heat = threading.RLock()  # kr and us share one branch

    # --- remote data repository -------------------------------------------------------
    def remote_head(self, branch):
        line = git(self.root, "ls-remote", "--refs", self.data, "refs/heads/" + branch, token=self.writer)
        return line.split()[0] if line else ""

    def fetch(self, branch):
        ref = "refs/heads/" + branch
        git(self.stage, "fetch", "--no-tags", self.data, "+" + ref + ":" + ref, token=self.writer)
        return git(self.stage, "rev-parse", ref)

    def push(self, branch, old, tree, parent=None, message=None):
        args = ["-p", parent] if parent else []  # data branches carry no history; auth keeps a chain
        commit = git(self.stage, "commit-tree", tree, *args, "-m", message or "Validated " + branch)
        ref = "refs/heads/" + branch
        git(self.stage, "push", "--force-with-lease=" + ref + ":" + old, self.data, commit + ":" + ref,
            token=self.writer)
        check(self.remote_head(branch) == commit)
        return commit

    # --- private source checkout ------------------------------------------------------
    def checkout(self, history=True):
        git(self.root, "init", "-q", "-b", "main")
        # tools.manual refuses to run unless origin is the official private repository.
        git(self.root, "remote", "add", "origin", "https://github.com/" + SOURCE + ".git")
        # Full history: the valuation history replays config/accounts.json changes.
        depth = [] if history else ["--depth=1"]  # token renewal needs only the hash-pinned lock file
        venv = self.work / "venv"
        (self.work / "home").mkdir(mode=0o700, parents=True)
        git(self.root, "init", "-q", "--bare", str(self.stage))
        # Install from the lock file alone while the history downloads; checked against the checkout below.
        with ThreadPoolExecutor(3) as pool:
            fetched = pool.submit(git, self.root, "fetch", "--no-tags", *depth, self.source, "refs/heads/main",
                                  token=self.reader)
            tool = pool.submit(self.install_tool)
            self.auth = pool.submit(self.fetch, AUTH)  # ensure_token() reads the result, or raises its error
            subprocess.run([sys.executable, "-m", "venv", "--without-pip", str(venv)], env=clean_env(), check=True,
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=60)
            early = read_lock(self.reader)
            tool.result()
            self.install(early)
            fetched.result()
        self.pin = git(self.root, "rev-parse", "FETCH_HEAD")
        check(SHA.fullmatch(self.pin))
        git(self.root, "checkout", "-q", "--detach", self.pin)
        lock = (self.root / ".github/board.lock").read_bytes()
        if lock != early:  # main moved between the two reads
            self.install(lock)

    def unit(self, name):
        """A second checkout of the same commit, so that units can collect at the same time."""
        other = copy.copy(self)
        other.root = self.root.parent / name
        other.root.mkdir(mode=0o700)
        git(other.root, "init", "-q", "-b", "main")
        (other.root / ".git/objects/info/alternates").write_text(str(self.root / ".git/objects") + "\n")
        git(other.root, "remote", "add", "origin", "https://github.com/" + SOURCE + ".git")
        git(other.root, "checkout", "-q", "--detach", self.pin)
        other.stage = other.root / ".git" / "publication.git"
        git(other.root, "init", "-q", "--bare", str(other.stage))
        token = self.root / ".git/advisor-manual/.kis_token.enc"
        if token.exists():
            (other.root / ".git/advisor-manual").mkdir(mode=0o700)
            (other.root / ".git/advisor-manual/.kis_token.enc").write_bytes(token.read_bytes())
        return other

    def install(self, lock):
        path = self.work / "board.lock"
        path.write_bytes(lock)
        self.quiet([str(self.work / "uv/bin/uv"), "pip", "install", "-q", "--no-cache", "--no-config", "--compile-bytecode",
                    "--python", str(self.work / "venv/bin/python"), "--only-binary", ":all:", "--require-hashes",
                    "-r", str(path)])

    def install_tool(self):
        """uv installs the lock file in about 3 s; pip needs about 7 s."""
        self.quiet([sys.executable, "-m", "pip", "install", "-q", "--target", str(self.work / "uv"), "--no-deps",
                    "--disable-pip-version-check", "--no-cache-dir", "--only-binary=:all:", "--require-hashes",
                    "-r", str(HERE / "uv-tool.lock")])

    def quiet(self, command):
        subprocess.run(command, cwd=self.work, env=clean_env(HOME=str(self.work / "home")), check=True,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=180)

    def child_env(self, **extra):
        env = clean_env(HOME=str(self.work / "home"), TZ="Asia/Seoul", **extra)
        for key in ("KIS_APP_KEY", "KIS_APP_SECRET"):
            env[key] = os.environ[key]
        return env

    # --- KIS token: one shared, encrypted state on the auth branch ---------------------
    def kis(self, action, blob):
        check(isinstance(blob, str) and 1 < len(blob) <= 32000 and BLOB.fullmatch(blob))
        out = subprocess.run([str(self.work / "venv/bin/python"), "-I", "-B", str(HERE / "kis_state.py"), action],
                             cwd=self.root, env=self.child_env(), input=blob.encode("ascii"), check=True,
                             stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=25)
        return json.loads(out.stdout)

    def write_auth(self, old, state):
        blob = git(self.stage, "hash-object", "-w", "--stdin", input=state.encode("ascii"))
        tree = git(self.stage, "mktree", input=f"100644 blob {blob}\tstate.fernet\n".encode("ascii"))
        return self.push(AUTH, old, tree, parent=old, message="Advance private authentication state")

    def ensure_token(self):
        old = self.auth.result()
        plan = self.kis("plan", git(self.stage, "show", old + ":state.fernet"))
        if plan["decision"] == "reserve":
            # Only the run whose reservation wins the lease may make the single provider request.
            reserved = self.kis("reserve", git(self.stage, "show", old + ":state.fernet"))["state"]
            old = self.write_auth(old, reserved)
            ready = self.kis("issue", reserved)
            self.write_auth(old, ready["state"])
            plan = {"decision": "reuse", "cache": ready["cache"]}
        if plan["decision"] != "reuse":
            return False  # daily issuance window not open yet: collectors fall back or report
        cache = self.root / ".git" / "advisor-manual"  # tools.manual reads its token cache here
        cache.mkdir(mode=0o700, exist_ok=True)
        (cache / ".kis_token.enc").write_text(plan["cache"], encoding="ascii")
        return True

    # --- collection ---------------------------------------------------------------------
    def collect(self, target):
        ref = "refs/heads/" + (BOARD if target == "board" else HEAT)
        before = git(self.stage, "rev-parse", ref)
        for seconds in TIMEOUT[target]:
            problem = self.attempt(target, seconds)
            # A child that staged its result and then hung on exit has done its work; validate() still decides.
            if not problem or git(self.stage, "rev-parse", ref) != before:
                return None
        return problem

    def attempt(self, target, seconds):
        env = self.child_env(ADVISOR_STAGE_SHA=self.pin, KIS_PACE_FILE=str(self.pace))
        for key in ("GITHUB_REPOSITORY", "GITHUB_REF", "GITHUB_EVENT_NAME", "GITHUB_ACTIONS"):
            env[key] = os.environ[key]
        with subprocess.Popen([str(self.work / "venv/bin/python"), "-B", "-m", "tools.manual", target, "--publish"],
                              cwd=self.root, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                              stderr=subprocess.PIPE, start_new_session=True) as child:
            try:
                _, err = child.communicate(timeout=seconds)
            except subprocess.TimeoutExpired:
                os.killpg(child.pid, signal.SIGKILL)
                _, err = child.communicate()
                stages = STAGE.findall(err.decode("utf-8", "replace"))
                return "timeout" + (" at " + stages[-1] if stages else "")
        if child.returncode == 0:
            return None
        # tools.manual prints a fixed Korean reason after "보류:" with no provider output in it.
        last = err.decode("utf-8", "replace").strip().splitlines()[-1:] or [""]
        return last[0] if last[0].startswith("보류: ") else "collector failed"

    def publish(self, target):
        branch = BOARD if target == "board" else HEAT
        with self.heat if branch == HEAT else nullcontext():
            old, before = self.base(target, branch)
            if old is None:
                return "blocked (universe initialization failed)"
        problem = self.collect(target)
        if problem:
            return "blocked (" + problem + ")"
        new = git(self.stage, "rev-parse", "refs/heads/" + branch)
        if new == old:
            return "unchanged"  # e.g. closed market whose close is already published
        validate(self.stage, before, old, new, target)
        if branch == BOARD:
            self.push(branch, old, git(self.stage, "rev-parse", new + "^{tree}"))
        else:
            with self.heat:
                self.push_market(old, new, target)
        return "published"

    def push_market(self, old, new, target):
        """Put this unit's file on the current branch head: the other market may have published meanwhile."""
        head = self.fetch(HEAT)
        other = {"kr": "us", "us": "kr"}.get(target)
        check(head == old or git(self.stage, "diff", "--name-only", old, head) == MAPS.get(other))
        rows = {}
        for rev in (head, new):
            for row in git(self.stage, "ls-tree", rev).splitlines():
                path = row.split("\t", 1)[1]
                if rev == head or path == MAPS[target]:
                    rows[path] = row
        tree = git(self.stage, "mktree", input=("\n".join(rows.values()) + "\n").encode("ascii"))
        self.push(HEAT, head, tree)

    def base(self, target, branch):
        old = self.fetch(branch)
        before = read_tree(self.stage, old, branch)
        if target in ("kr", "us") and set(before[MAPS["universe"]]) == {"built_at"}:
            # Bootstrap in a separate, leased commit. A market unit may change only its own file.
            status = self.publish("universe")
            if status != "published":
                return None, None
            old = self.fetch(branch)
            before = read_tree(self.stage, old, branch)
            check(before[MAPS["universe"]].get("schema") == 1)
        return old, before


def read_tree(repo, rev, branch):
    docs = {}
    for row in git(repo, "ls-tree", "-z", rev).rstrip("\0").split("\0"):
        meta, path = row.split("\t", 1)
        check(meta.startswith("100644 blob "))
        if branch == BOARD:
            check(path in (SNAP, WORTH) or re.fullmatch(r"(bars|barsrecent|hourly|heatbars)--[^/]+\.json", path))
        else:
            check(path in MAPS.values())
        if path in (SNAP, WORTH, *MAPS.values()):
            docs[path] = json.loads(git(repo, "show", rev + ":" + path))
    check(set(docs) == ({SNAP, WORTH} if branch == BOARD else set(MAPS.values())))
    return docs


def when(value):
    ts = datetime.fromisoformat(value)
    check(ts.tzinfo is not None and ts <= datetime.now(timezone.utc))
    return ts


def validate(repo, before, old, new, target):
    after = read_tree(repo, new, BOARD if target == "board" else HEAT)
    if target == "board":
        snap, worth = after[SNAP], after[WORTH]
        check(when(snap["asof"]) > when(before[SNAP]["asof"]))
        check(snap["quality"] == "ok" and not snap["errors"] and not snap["stale_quotes"])
        check(snap["history_source_asof"] == snap["asof"] and when(snap["history_asof"]) >= when(snap["asof"]))
        # The valuation stores minutes, the snapshot seconds.
        check(when(snap["asof"]).replace(second=0, microsecond=0) <= when(worth["asof"]) <= when(snap["history_asof"]))
        check(not worth["missing"] and worth["t"] and worth["v"])
    else:
        path = MAPS[target]
        check(git(repo, "diff", "--name-only", old, new) == path)  # never touch the other market
        field = "built_at" if target == "universe" else "collected_at"
        prior, current = before[path], after[path]
        stamp = when(current[field])
        if target == "universe":
            check(stamp > when(prior[field]))
            check(current["schema"] == 1 and current["indexes"] and current["securities"])
            return
        market = target.upper()
        check(current["market"] == market and current["schema"] == 3)
        check(current["session"] in ("open", "closed") and current["indexes"] and current["securities"])
        check(datetime.strptime(current["trade_date"], "%Y-%m-%d").date().isoformat() == current["trade_date"])
        start = when(current["collected_from"])
        check(start <= stamp)
        if prior != {"market": market}:
            check(prior["market"] == market and start > when(prior[field]))
            check(current["trade_date"] >= prior["trade_date"])
            if current["trade_date"] == prior["trade_date"] and prior["session"] == "closed":
                check(current["session"] == "closed")


def main(target):
    check(target in TARGETS)
    os.umask(0o077)
    reader, writer = os.environ["SOURCE_READ"], os.environ["DATA_WRITE"]
    check(reader and writer and reader != writer)
    started = time.monotonic()
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp) / "main"
        root.mkdir()
        pub = Publisher(root, reader, writer)
        pub.checkout(history=target != "token")
        print(f"setup: done ({time.monotonic() - started:.0f}s)", flush=True)
        kis = "skipped"
        if target != "universe":
            try:
                kis = "ready" if pub.ensure_token() else "waiting"
            except Exception:
                kis = "blocked"  # an unconfirmed issuance stays reserved, never retried
            print("kis: " + kis, flush=True)

        def run(unit):
            begin = time.monotonic()
            try:
                status = (pub if unit == TARGETS[target][0] else pub.unit(unit)).publish(unit)
            except Exception:
                status = "blocked"  # never print exception text: it may hold paths or responses
            print(f"{unit}: {status} ({time.monotonic() - begin:.0f}s)", flush=True)
            return status

        # All units at once: a slow or stuck source delays only its own unit.
        with ThreadPoolExecutor(3) as pool:
            results = [f.result() for f in as_completed([pool.submit(run, unit) for unit in TARGETS[target]])]
    check(not any(s.startswith("blocked") for s in results))
    check(target != "token" or kis != "blocked")  # a failed renewal run must not look green


if __name__ == "__main__":
    try:
        main(sys.argv[1])
    except Exception:
        sys.exit("Publication incomplete. Earlier valid data is kept.")
