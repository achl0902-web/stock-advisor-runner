"""Collect new DART disclosures and publish them to the private stock-advisor-data repository.

The only personal data this run may receive is stock codes. It downloads just the collector code and two
config files from stock-advisor (a blobless fetch: account, order and plan files never reach this machine)
and stops if the target file holds anything but codes. The state goes to the disclosure-watch branch as one
commit on top of the head read at the start. The public log shows only a status word.
"""
from datetime import datetime, timedelta, timezone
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
_spec = importlib.util.spec_from_file_location("market_calendar", HERE / "market_calendar.py")  # -I: no sys.path import
calendar = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(calendar)
publish, Blocked = calendar.publish, calendar.Blocked
check, git, clean_env, raw = publish.check, publish.git, publish.clean_env, calendar.raw

STATE, ETF = "disclosure_state.json", "etf_watch.json"
CONFIG = ("disclosure_targets.json", "etf.json")
SOURCE_PATHS = ("/advisor/", "/" + calendar.LOCK, *("/config/" + name for name in CONFIG))
CODE = re.compile("[0-9A-Z]{6}")
TIMEOUT = 600


class Disclosures(calendar.Calendar):
    branch, files = "disclosure-watch", ("README.md", STATE, ETF)

    def snapshot(self):
        git(self.root, "init", "-q", "-b", "main")
        for key, value in (("remote.origin.url", self.source), ("remote.origin.promisor", "true"),
                           ("remote.origin.partialclonefilter", "blob:none")):
            git(self.root, "config", key, value)
        git(self.root, "fetch", "--no-tags", "--depth=1", "--filter=blob:none", "origin", "refs/heads/main",
            token=self.reader)
        git(self.root, "sparse-checkout", "set", "--no-cone", *SOURCE_PATHS)
        # Only now are file contents downloaded, and only those of SOURCE_PATHS.
        git(self.root, "checkout", "-q", "--detach", "FETCH_HEAD", token=self.reader)
        check(sorted(os.listdir(self.root / "config")) == sorted(CONFIG))
        targets = json.loads((self.root / "config" / CONFIG[0]).read_text(encoding="utf-8"))
        if set(targets) != {"stocks", "holdings"} or not all(
                isinstance(c, str) and CODE.fullmatch(c) for codes in targets.values() for c in codes):
            raise Blocked("targets are not plain codes")

    def kis_cache(self, env):
        """The shared KIS token, read only. Without it the collector keeps the last known ETF members."""
        try:
            ref = "refs/heads/" + publish.AUTH
            git(self.stage, "fetch", "--no-tags", "--depth=1", self.data, "+" + ref + ":" + ref, token=self.writer)
            out = subprocess.run([str(self.work / "venv/bin/python"), "-I", "-B", str(HERE / "kis_state.py"), "plan"],
                                 input=raw(self.stage, "show", ref + ":state.fernet"), env=env, check=True,
                                 stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=25)
            plan = json.loads(out.stdout)
            if plan["decision"] != "reuse":  # renewal belongs to kis-token.yml
                return {}
            path = self.work / "kis-token.enc"
            path.write_text(plan["cache"], encoding="ascii")
            return {"KIS_TOKEN_CACHE": str(path)}
        except Exception:
            return {}

    def collect(self, folder):
        """True when every lookup worked. The collector saves what it did get before it reports a failure."""
        env = clean_env(HOME=str(self.work / "home"), TZ="Asia/Seoul")
        kis = {k: os.environ.get(k, "") for k in ("KIS_APP_KEY", "KIS_APP_SECRET")}
        env.update(kis, DART_API_KEY=self.dart, **self.kis_cache({**env, **kis}))
        with subprocess.Popen([str(self.work / "venv/bin/python"), "-B", "-m", "advisor.disclosurewatch", str(folder)],
                              cwd=self.root, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                              stderr=subprocess.DEVNULL, start_new_session=True) as child:
            try:
                child.wait(timeout=TIMEOUT)
            except subprocess.TimeoutExpired:
                os.killpg(child.pid, signal.SIGKILL)
                child.wait()
                raise Blocked("collector timeout") from None
        return child.returncode == 0

    def run(self):
        started = datetime.now(timezone.utc)
        self.snapshot()
        old = self.head()
        if not old:  # an empty start would silently treat everything filed so far as already seen
            raise Blocked("no earlier state")
        folder = self.work / "state"
        folder.mkdir(parents=True)
        before = {}
        for name in (STATE, ETF):
            body = raw(self.stage, "show", old + ":" + name)
            (folder / name).write_bytes(body)
            before[name] = json.loads(body)
        self.install()
        complete = self.collect(folder)
        try:
            files = {name: (folder / name).read_bytes() for name in self.files}
            validate(before, {name: json.loads(files[name]) for name in before}, started)
        except Exception:
            raise Blocked("invalid output") from None
        self.push(old, files, "Disclosures " + started.isoformat(timespec="minutes"))
        return complete


def validate(before, after, started):
    # checked_at is written in minutes, so allow the minute the run started in.
    check(started - timedelta(minutes=1) <= calendar.utc(after[ETF]["checked_at"]) <= datetime.now(timezone.utc))
    urls = lambda doc: {(code, d["url"]) for code, st in doc[STATE].items() for d in st.get("pending", [])}
    check(urls(before) <= urls(after))  # found disclosures are never dropped here
    unread = {k for k, e in before[ETF].get("events", {}).items() if not set(e["etfs"]) <= set(e["handled"])}
    check(unread <= set(after[ETF]["events"]))


def main():
    os.umask(0o077)
    reader, writer = os.environ["SOURCE_READ"], os.environ["DATA_WRITE"]
    check(reader and writer and reader != writer)
    with tempfile.TemporaryDirectory() as tmp:
        watch = Disclosures(Path(tmp), publish.private_url(publish.SOURCE, reader),
                            publish.private_url(publish.DATA, writer), reader, writer, os.environ["DART_API_KEY"])
        try:
            status = "published" if watch.run() else "published (some lookups failed)"
        except Blocked as e:
            status = "blocked (" + str(e) + ")"
        except Exception:
            status = "blocked"  # never print exception text: it may hold codes, paths or responses
    print("disclosures: " + status, flush=True)
    check(status == "published")


if __name__ == "__main__":
    try:
        main()
    except Exception:
        sys.exit("Disclosure check incomplete. Earlier published state is kept.")
