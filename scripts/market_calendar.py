"""Build the market calendar with an approved stock-advisor commit and publish it to stock-advisor-data.

The code that runs is the commit named in calendar.pin, which must be on stock-advisor main.
Data inputs (config/*.json, the disclosure state, ETF history files) come from the main commit
fetched once at the start, and candidates from the event-candidates branch head fetched in the
same request, so later pushes to either branch cannot mix snapshots within a run. The result is
one commit on market-calendar whose parent is the head read at the start; it is pushed without
force, so GitHub refuses it unless it fast-forwards. The public log shows only a status word.
"""
from datetime import datetime, timedelta, timezone
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import re
import signal
import subprocess
import sys
import tempfile

HERE = Path(__file__).resolve().parent
_spec = importlib.util.spec_from_file_location("publish", HERE / "publish.py")  # -I: no sys.path import
publish = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(publish)
check, git, clean_env, private_url, SHA = (publish.check, publish.git, publish.clean_env,
                                           publish.private_url, publish.SHA)

PIN = HERE.parent / "calendar.pin"
BRANCH = "market-calendar"
CANDIDATES = "event-candidates"  # stock-advisor branch with no workflows; Muse commits candidates.json
CANDIDATE_FILE = "candidates.json"
LOCK = ".github/events.lock"
DATA_ROOTS = ("config", "etfwatch/data", "reports/disclosure_state.json")
DATA_PATH = re.compile(r"config/[A-Za-z0-9_.-]+\.json|etfwatch/data/[A-Za-z0-9_.-]+\.(csv|json)"
                       r"|reports/disclosure_state\.json")
FILES = ("events.json", "candidates.json", "audit.json", "manifest.json")
EVENT_KEYS = ("asof", "from", "to", "items", "errors", "discovery_status", "sources")
SOURCE_STATUS = {"ok", "stale", "fallback", "unavailable"}
MAX_CANDIDATE_BYTES = 256_000
TIMEOUT = 900


class Blocked(Exception):
    """A fixed, public reason. Never built from collector output or exception text."""


def raw(repo, *args):
    """Exact bytes of a local git object (publish.git strips its output)."""
    return subprocess.check_output(["git", *args], cwd=repo, env=clean_env(), stderr=subprocess.DEVNULL)


def utc(value):
    ts = datetime.fromisoformat(value)
    check(ts.tzinfo is not None)
    return ts.astimezone(timezone.utc)


class Calendar:
    branch, files = BRANCH, FILES  # disclosures.py publishes another branch the same way

    def __init__(self, root, source, data, reader="", writer="", dart="", fred=""):
        self.root, self.source, self.data = root, source, data
        self.reader, self.writer, self.dart, self.fred = reader, writer, dart, fred
        self.stage = root / ".git" / "calendar.git"
        self.work = root / ".git" / "calendar-runtime"

    # --- one snapshot of the private source --------------------------------------------
    def snapshot(self, pin):
        check(SHA.fullmatch(pin))
        git(self.root, "init", "-q", "-b", "main")
        heads = git(self.root, "ls-remote", "--refs", self.source, "refs/heads/main",
                    "refs/heads/" + CANDIDATES, token=self.reader)
        refs = ["+refs/heads/main:refs/snapshot/main"]
        if "refs/heads/" + CANDIDATES in heads.split():
            refs.append("+refs/heads/" + CANDIDATES + ":refs/snapshot/candidates")
        # Full history of main: the pin must be one of its commits. One fetch fixes both heads.
        git(self.root, "fetch", "--no-tags", self.source, *refs, token=self.reader)
        self.data_sha = git(self.root, "rev-parse", "refs/snapshot/main")
        self.candidate_sha = (git(self.root, "rev-parse", "refs/snapshot/candidates")
                              if len(refs) == 2 else None)
        try:
            git(self.root, "merge-base", "--is-ancestor", pin, self.data_sha)
        except subprocess.CalledProcessError:
            raise Blocked("pin not on main") from None
        self.pin = pin
        git(self.root, "checkout", "-q", "--detach", pin)
        self.overlay()

    def overlay(self):
        """Replace the pinned commit's data files with those of the main snapshot."""
        rows = git(self.root, "ls-tree", "-r", "-z", self.data_sha, "--", *DATA_ROOTS)
        wanted = {}
        for row in filter(None, rows.split("\0")):
            meta, path = row.split("\t", 1)
            if DATA_PATH.fullmatch(path):
                check(meta.startswith("100644 blob "))  # no links or executables
                wanted[path] = meta.split()[2]
        pinned = git(self.root, "ls-tree", "-r", "-z", "--name-only", self.pin, "--", *DATA_ROOTS)
        for path in filter(None, pinned.split("\0")):
            if DATA_PATH.fullmatch(path) and path not in wanted:
                (self.root / path).unlink()
        for path, blob in wanted.items():
            target = self.root / path
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(raw(self.root, "cat-file", "blob", blob))

    def candidates(self, into):
        """Candidate bytes and their commit time, or (None, None) when there is no file."""
        if not self.candidate_sha:
            return None, None
        try:
            blob = git(self.root, "rev-parse", "--verify", "-q", self.candidate_sha + ":" + CANDIDATE_FILE)
        except subprocess.CalledProcessError:
            return None, None
        body = raw(self.root, "cat-file", "blob", blob)
        if len(body) > MAX_CANDIDATE_BYTES:
            return None, None  # the collector then reports discovery as failed
        into.write_bytes(body)
        return body, git(self.root, "show", "-s", "--format=%cI", self.candidate_sha)

    # --- previous publication ----------------------------------------------------------
    def head(self):
        """Fetch the published branch head, or None before the first publication."""
        git(self.root, "init", "-q", "--bare", str(self.stage))
        ref = "refs/heads/" + self.branch
        line = git(self.root, "ls-remote", "--refs", self.data, ref, token=self.writer)
        if not line:
            return None
        git(self.stage, "fetch", "--no-tags", "--depth=1", self.data, "+" + ref + ":" + ref, token=self.writer)
        old = git(self.stage, "rev-parse", ref)
        check(old == line.split()[0])
        names = git(self.stage, "ls-tree", "--name-only", old).splitlines()
        check(sorted(names) == sorted(self.files))
        return old

    def previous(self):
        old = self.head()
        return old, json.loads(raw(self.stage, "show", old + ":events.json")) if old else {}

    def bootstrap(self):
        """First publication only: start from the calendar the private workflow last wrote, so
        sources that fail now keep their earlier rows (marked stale) instead of reading as empty."""
        try:
            doc = json.loads(raw(self.root, "show", self.data_sha + ":reports/events.json"))
        except (subprocess.CalledProcessError, ValueError):
            return {}
        return doc if isinstance(doc, dict) else {}

    # --- collection ----------------------------------------------------------------------
    def install(self):
        if not (self.root / LOCK).is_file():
            raise Blocked("lock missing")
        (self.work / "home").mkdir(mode=0o700, parents=True)
        venv = self.work / "venv"
        for args in ([sys.executable, "-m", "venv", str(venv)],
                     [str(venv / "bin/python"), "-m", "pip", "install", "-q", "--disable-pip-version-check",
                      "--no-cache-dir", "--only-binary=:all:", "--require-hashes", "-r", LOCK]):
            subprocess.run(args, cwd=self.root, env=clean_env(HOME=str(self.work / "home")), check=True,
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=300)

    def collect(self, out, previous, candidates, candidate_time):
        env = clean_env(HOME=str(self.work / "home"), TZ="Asia/Seoul")
        keys = {"DART_API_KEY": self.dart, "FRED_API_KEY": self.fred}
        env.update({name: key for name, key in keys.items() if key})  # the only secrets the collector receives
        args = [str(self.work / "venv/bin/python"), "-B", "-m", "advisor.events", "--out", str(out),
                "--previous", str(previous), "--candidates", str(candidates)]
        if candidate_time:
            args += ["--candidate-time", candidate_time]
        with subprocess.Popen(args, cwd=self.root, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                              stderr=subprocess.DEVNULL, start_new_session=True) as child:
            try:
                child.wait(timeout=TIMEOUT)
            except subprocess.TimeoutExpired:
                os.killpg(child.pid, signal.SIGKILL)
                child.wait()
                raise Blocked("collector timeout") from None
        if child.returncode:
            raise Blocked("collector failed")

    # --- publication -----------------------------------------------------------------------
    def push(self, old, files, message):
        rows = []
        for name in self.files:
            blob = git(self.stage, "hash-object", "-w", "--stdin", input=files[name])
            rows.append(f"100644 blob {blob}\t{name}\n")
        tree = git(self.stage, "mktree", input="".join(rows).encode())
        commit = git(self.stage, "commit-tree", tree, *(["-p", old] if old else []), "-m", message)
        try:  # no force: refused unless it fast-forwards from what this run read
            git(self.stage, "push", self.data, commit + ":refs/heads/" + self.branch, token=self.writer)
        except subprocess.CalledProcessError:
            raise Blocked("push refused") from None
        line = git(self.root, "ls-remote", "--refs", self.data, "refs/heads/" + self.branch, token=self.writer)
        check(line.split()[0] == commit)
        return commit

    def run(self, pin, now=None):
        started = now or datetime.now(timezone.utc)
        self.snapshot(pin)
        old, before = self.previous()
        tmp = self.work / "io"
        tmp.mkdir(parents=True)
        prev_path, cand_path, out = tmp / "previous.json", tmp / "candidates.json", tmp / "events.json"
        if not before:
            before = self.bootstrap()
        if before:
            prev_path.write_text(json.dumps(before), encoding="utf-8")
        body, candidate_time = self.candidates(cand_path)
        self.install()
        self.collect(out, prev_path, cand_path, candidate_time)
        try:
            doc = json.loads(out.read_text(encoding="utf-8"))
            events, audit = validate(doc, before, started)
        except Exception:
            raise Blocked("invalid output") from None
        files = {"events.json": dump(events), "audit.json": dump(audit),
                 "candidates.json": body if body is not None else b"null\n"}
        manifest = {
            "schema": 1,
            "published_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "events_asof": events["asof"],
            "approved_source_sha": self.pin,
            "data_sha": self.data_sha,
            "candidate_sha": self.candidate_sha,
            "candidate_committed_at": candidate_time,
            "previous_commit": old,
            "runner_sha": os.environ.get("GITHUB_SHA"),
            "run_id": os.environ.get("GITHUB_RUN_ID"),
            "files": {k: hashlib.sha256(v).hexdigest() for k, v in sorted(files.items())},
        }
        files["manifest.json"] = dump(manifest)
        return self.push(old, files, "Calendar " + events["asof"] + " from " + self.pin[:12])


def dump(doc):
    return (json.dumps(doc, ensure_ascii=False, indent=1) + "\n").encode()


def validate(doc, before, started):
    check(isinstance(doc, dict) and all(k in doc for k in EVENT_KEYS) and isinstance(doc.get("discovery"), dict))
    asof = utc(doc["asof"])
    # asof is written in minutes, so allow the minute the run started in.
    check(started - timedelta(minutes=1) <= asof <= datetime.now(timezone.utc))
    if before.get("asof"):
        check(asof > utc(before["asof"]))
    check(isinstance(doc["items"], list) and isinstance(doc["errors"], list))
    for x in doc["items"]:
        check(isinstance(x, dict) and all(isinstance(x.get(k), str) for k in ("date", "kind", "title")))
        check(doc["from"] <= x["date"] <= doc["to"])
    check(isinstance(doc["sources"], dict) and doc["sources"])
    check(all(isinstance(v, dict) and v.get("status") in SOURCE_STATUS for v in doc["sources"].values()))
    return {k: doc[k] for k in EVENT_KEYS}, {"asof": doc["asof"], "discovery": doc["discovery"]}


def main():
    os.umask(0o077)
    reader, writer = os.environ["SOURCE_READ"], os.environ["DATA_WRITE"]
    check(reader and writer and reader != writer)
    pin = PIN.read_text(encoding="ascii").strip()
    with tempfile.TemporaryDirectory() as tmp:
        cal = Calendar(Path(tmp), private_url(publish.SOURCE, reader), private_url(publish.DATA, writer),
                       reader, writer, os.environ.get("DART_API_KEY", ""), os.environ.get("FRED_API_KEY", ""))
        try:
            cal.run(pin)
            status = "published"
        except Blocked as e:
            status = "blocked (" + str(e) + ")"
        except Exception:
            status = "blocked"  # never print exception text: it may hold paths or responses
    print("calendar: " + status, flush=True)
    check(status == "published")


if __name__ == "__main__":
    try:
        main()
    except Exception:
        sys.exit("Calendar publication incomplete. Earlier published calendar is kept.")
