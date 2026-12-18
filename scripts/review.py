"""Private review mailbox. Public output contains only fixed status messages."""
import json
import hashlib
import hmac
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile

from publish import Publisher, check, git, SHA

IN = "review-request/"
OUT = "review-result/"
ID = re.compile(r"[0-9a-f]{32}")
RUN = re.compile(r"[0-9]{8}-[0-9]{4}-[A-Z0-9-]+")
NAME = re.compile(r"[A-Za-z0-9_.-]{1,120}")
MAX_FILE = 8_000_000
MAX_TOTAL = 24_000_000
STAGES = {"prepare", "research", "delta", "analysis"}
# Raw provider responses and logs can contain secrets. Never export them.
EXCLUDED = {"raw.json", "collect.log"}
OPTIONAL = ("DART_API_KEY", "FRED_API_KEY", "FINNHUB_API_KEY")


def request(doc):
    check(isinstance(doc, dict) and doc.get("version") == 1)
    step = doc.get("step")
    check(step in STAGES)
    if step == "prepare":
        check(set(doc) <= {"version", "step", "query", "market", "account", "name", "intent"})
        check(set(doc) >= {"version", "step", "query", "market", "account", "intent"})
        check(isinstance(doc["query"], str) and 0 < len(doc["query"]) <= 80 and not doc["query"].startswith("-"))
        check(doc["market"] in ("KR", "US", "CRYPTO"))
        check(doc["account"] in ("main", "bio", "pension", "crypto"))
        check(isinstance(doc["intent"], dict) and isinstance(doc["intent"].get("type"), str))
        check(len(json.dumps(doc["intent"])) <= 10000)
        if "name" in doc:
            check(isinstance(doc["name"], str) and 0 < len(doc["name"]) < 80 and not doc["name"].startswith("-"))
    else:
        check(set(doc) == {"version", "step", "previous", "input"})
        check(isinstance(doc["previous"], str) and SHA.fullmatch(doc["previous"]))
        if step == "analysis":
            votes = doc["input"]
            check(isinstance(votes, dict) and 0 < len(votes) <= 3 and set(votes) <= {"1", "2", "3"})
            check(all(isinstance(v, dict) for v in votes.values()))
        else:
            check(isinstance(doc["input"], dict))
    return doc


def read_tree(pub, rev):
    tree, total = {}, 0
    rows = git(pub.stage, "ls-tree", "-rz", rev).split("\0")
    for row in filter(None, rows):
        meta, name = row.split("\t")
        mode, kind, sha = meta.split()
        check(mode == "100644" and kind == "blob" and SHA.fullmatch(sha))
        check(all(NAME.fullmatch(x) and x not in (".", "..") for x in name.split("/")))
        size = int(git(pub.stage, "cat-file", "-s", sha))
        total += size
        check(size <= MAX_FILE and total <= MAX_TOTAL)
        # cat-file preserves whitespace, unlike publish.git's strip().
        data = subprocess.check_output(["git", "cat-file", "blob", sha], cwd=pub.stage,
                                       stderr=subprocess.DEVNULL)
        tree[name] = data
    return tree


def receive(pub, branch, expected):
    check(pub.fetch(branch) == expected)
    return read_tree(pub, expected)


def send(pub, branch, old, files):
    rows = []
    for name, data in sorted(files.items()):
        for k in ("KIS_APP_KEY", "KIS_APP_SECRET", "SOURCE_READ", "DATA_WRITE", *OPTIONAL):
            secret = os.environ.get(k, "").encode()
            check(len(secret) < 6 or secret not in data)
        # Nested names are represented by an index, not mktree path tricks.
        check(all(NAME.fullmatch(x) and x not in (".", "..") for x in name.split("/")))
        check(len(data) <= MAX_FILE)
        blob = git(pub.stage, "hash-object", "-w", "--stdin", input=data)
        rows.append(f"100644 {blob}\t{name}\n")
    check(sum(map(len, files.values())) <= MAX_TOTAL)
    index = pub.stage / "review-index"
    index.unlink(missing_ok=True)
    from publish import clean_env
    env = clean_env(GIT_INDEX_FILE=str(index))
    # No tokens or external commands in these local Git operations.
    subprocess.run(["git", "update-index", "--index-info"], cwd=pub.stage, input="".join(rows).encode(),
                   env=env, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    tree = subprocess.check_output(["git", "write-tree"], cwd=pub.stage, env=env,
                                  stderr=subprocess.DEVNULL).decode().strip()
    return pub.push(branch, old, tree, parent=old or None, message="Private review result")


def install_review_dependencies(pub):
    # The existing board lock does not include every research dependency.
    # Install declared private-project dependencies without credentials in the child environment.
    python = pub.work / "venv/bin/python"
    from publish import clean_env
    subprocess.run([str(python), "-m", "pip", "install", "--quiet", "--disable-pip-version-check",
                    "--only-binary=:all:", "-r", "requirements.txt"],
                   cwd=pub.root, env=clean_env(HOME=str(pub.work / "home")),
                   check=True, timeout=240, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    return python


def cli(pub, python, *args):
    env = pub.child_env()
    cache = pub.root / ".git/advisor-manual/.kis_token.enc"
    if cache.is_file():
        env["KIS_TOKEN_CACHE"] = str(cache)
    for k in OPTIONAL:
        if os.environ.get(k):
            env[k] = os.environ[k]
    proc = subprocess.run([str(python), "-B", "-m", "advisor.cli", *args],
                          cwd=pub.root, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=600)
    check(proc.returncode == 0)
    return proc.stdout.decode()


def mode(stdout):
    # actions.collect may print informational lines before the CLI's JSON.
    for match in re.finditer(r"(?m)^\{\s*$", stdout):
        try:
            val, _ = json.JSONDecoder().raw_decode(stdout[match.start():])
            if val.get("mode") in ("research", "verify", "analyze", "escalate", "tiebreak"):
                return val["mode"]
        except (ValueError, AttributeError):
            pass
    raise ValueError("missing next stage")


def restore(pub, files, manifest):
    run = manifest["run"]
    check(RUN.fullmatch(run) and manifest["source"] == pub.pin)
    for name, data in files.items():
        if name == "manifest.json":
            continue
        if name == "request.json":
            path = pub.root / "requests" / f"{run}.json"
        else:
            check(name.startswith("run/") and len(name.split("/")) == 2 and name.split("/")[-1] not in EXCLUDED)
            path = pub.root / "runs" / run / name.split("/")[-1]
        check(not path.exists() and not path.is_symlink())
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
    return run


def snapshot(pub, run):
    d = pub.root / "runs" / run
    files = {"request.json": (pub.root / "requests" / f"{run}.json").read_bytes()}
    for p in d.iterdir():
        if p.name in EXCLUDED:
            continue
        check(p.is_file() and not p.is_symlink() and NAME.fullmatch(p.name))
        data = p.read_bytes()
        # Explicitly refuse credential echoes before exporting.
        for k in ("KIS_APP_KEY", "KIS_APP_SECRET", "SOURCE_READ", "DATA_WRITE", *OPTIONAL):
            secret = os.environ.get(k, "").encode()
            check(len(secret) < 6 or secret not in data)
        files["run/" + p.name] = data
    return files


def execute(pub, python, doc, prior):
    step = doc["step"]
    if step == "prepare":
        check(not prior)
        before = set((pub.root / "runs").iterdir())
        # Read the shared token. Only the existing market/token workflows issue one.
        if doc["market"] != "CRYPTO":
            old = pub.fetch("kis-auth-state")
            plan = pub.kis("plan", git(pub.stage, "show", old + ":state.fernet"))
            if plan["decision"] == "reuse":
                cache = pub.root / ".git/advisor-manual/.kis_token.enc"
                cache.parent.mkdir(mode=0o700, exist_ok=True)
                cache.write_text(plan["cache"], encoding="ascii")
        args = ["prepare", "--local", "--market", doc["market"], "--account", doc["account"],
                "--request-json", json.dumps(doc["intent"], ensure_ascii=False)]
        if doc.get("name"):
            args += ["--name", doc["name"]]
        stdout = cli(pub, python, *args, "--", doc["query"])
        added = set((pub.root / "runs").iterdir()) - before
        check(len(added) == 1)
        run = added.pop().name
        check(RUN.fullmatch(run))
    else:
        manifest = unseal(prior)
        check(manifest["state"] == "waiting" and manifest["next"] == step)
        run = restore(pub, prior, manifest)
        d = "runs/" + run
        path = pub.work / "in.json"
        if step in ("research", "delta"):
            path.write_text(json.dumps(doc["input"], ensure_ascii=False))
            cli(pub, python, "add-" + step, d, str(path))
            stdout = cli(pub, python, "after-" + step, d)
        else:
            # Only currently requested slots are accepted; completed slots cannot be silently replaced.
            base = pub.root / d
            slots = {p.stem.rsplit("_", 1)[1] for p in base.glob("input_analysis_*.md")}
            check(set(doc["input"]) == slots)
            for slot, vote in sorted(doc["input"].items()):
                check(not (base / f"decision_{slot}.json").exists())
                path.write_text(json.dumps(vote, ensure_ascii=False))
                cli(pub, python, "validate", d, "analysis", str(path), "--slot", slot)
            stdout = cli(pub, python, "after-analysis", d, "--no-git")
    out = pub.root / "runs" / run
    if (out / "final_decision.json").exists() and (out / "report.md").exists():
        # Reuse the exact existing publication verifier, with secrets removed.
        env = pub.child_env()
        subprocess.run([str(python), "-B", "-c",
                        "from advisor.gitops import verify_publication; from pathlib import Path; import sys; verify_publication(Path(sys.argv[1]))",
                        "runs/" + run], cwd=pub.root, env=env, timeout=60, check=True,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        # Produce the ordinary alert projection without touching the private source ref.
        # The calling AI may publish the verified files with a source-head CAS only.
        subprocess.run([str(python), "-B", "-c",
                        "import json,sys; from pathlib import Path; from advisor import alerts,policy_source,store; from advisor.marketclock import now_kst; d=Path(sys.argv[1]); b=store.load(d/'brief.json'); cfg=policy_source.alerts(); cfg=cfg if (b.get('request') or {}).get('reference') else alerts.register_plan(cfg,d.name,b,store.load(d/'plan.json'),now_kst().date().isoformat()); Path(sys.argv[2]).write_text(json.dumps(cfg,ensure_ascii=False,indent=2)+'\\n')",
                        "runs/" + run, str(pub.work / "price_alerts.json")], cwd=pub.root,
                       env=env, timeout=60, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        return run, "complete", None
    m = mode(stdout)
    return run, "waiting", {"research":"research", "verify":"delta", "analyze":"analysis",
                            "escalate":"analysis", "tiebreak":"analysis"}[m]


def seal(files, manifest):
    hashes = {k: hashlib.sha256(v).hexdigest() for k, v in sorted(files.items())}
    body = dict(manifest, files=hashes)
    key = os.environ["KIS_APP_SECRET"].encode()
    check(bool(key))
    encoded = json.dumps(body, sort_keys=True, separators=(",", ":")).encode()
    body["mac"] = hmac.new(key, b"stock-advisor-review-v1\0" + encoded, hashlib.sha256).hexdigest()
    return json.dumps(body, sort_keys=True).encode()


def unseal(files):
    doc = json.loads(files["manifest.json"])
    unsigned = {k:v for k,v in doc.items() if k not in ("files", "mac")}
    actual = seal({k:v for k,v in files.items() if k != "manifest.json"}, unsigned)
    check(hmac.compare_digest(actual, files["manifest.json"]))
    return doc


def scan(pub):
    listing = git(pub.root, "ls-remote", "--refs", pub.data, "refs/heads/" + IN + "*", token=pub.writer)
    for row in listing.splitlines():
        rev, ref = row.split()
        job = ref.removeprefix("refs/heads/" + IN)
        if not ID.fullmatch(job):
            continue
        result = OUT + job
        old = pub.remote_head(result)
        prior = receive(pub, result, old) if old else {}
        if prior and unseal(prior)["request"] == rev:
            continue
        return job, rev, old, prior
    return None


def main():
    os.umask(0o077)
    with tempfile.TemporaryDirectory() as tmp:
        check(os.environ["SOURCE_READ"] != os.environ["DATA_WRITE"])
        pub = Publisher(Path(tmp), os.environ["SOURCE_READ"], os.environ["DATA_WRITE"])
        # Check for work before fetching the private source or installing dependencies.
        git(pub.root, "init", "-q", "-b", "main")
        git(pub.root, "init", "-q", "--bare", str(pub.stage))
        item = scan(pub)
        if not item:
            print("review: idle")
            return
        job, rev, old, prior = item
        phase = "request"
        try:
            files = receive(pub, IN + job, rev)
            check(set(files) == {"request.json"})
            doc = request(json.loads(files["request.json"]))
            check((not old and doc["step"] == "prepare") or (old and doc.get("previous") == old))
            # Publisher.checkout initializes the temporary source; remove only our init origin-free
            # repository and retain the fetched prior tree bytes in memory.
            import shutil
            shutil.rmtree(pub.root / ".git")
            phase = "source_checkout"
            pub.checkout()
            phase = "dependency_install"
            python = install_review_dependencies(pub)
            phase = doc["step"]
            run, state, nxt = execute(pub, python, doc, prior)
            phase = "publication_validation"
            result = snapshot(pub, run)
            if state == "complete":
                result["price_alerts.json"] = (pub.work / "price_alerts.json").read_bytes()
            if state == "complete":
                latest = git(pub.root, "ls-remote", "--refs", pub.source, "refs/heads/main", token=pub.reader).split()[0]
                check(latest == pub.pin)
            manifest = dict(version=1, request=rev, source=pub.pin, state=state, run=run, next=nxt)
        except Exception:
            # A failed step does not replace the last validated inputs; retain evidence for diagnosis.
            result = {k:v for k,v in prior.items() if k != "manifest.json"}
            manifest = dict(version=1, request=rev, state="failed", reason="review_step_failed", phase=phase)
        result["manifest.json"] = seal(result, manifest)
        if not pub.stage.is_dir():
            git(pub.root, "init", "-q", "-b", "main")
            git(pub.root, "init", "-q", "--bare", str(pub.stage))
        check(pub.remote_head(IN + job) == rev)
        if old:
            check(pub.fetch(OUT + job) == old)
        send(pub, OUT + job, old, result)
        print("review: " + manifest["state"])
        check(manifest["state"] != "failed")


if __name__ == "__main__":
    try:
        main()
    except BaseException:
        # No traceback, provider output, request data or secret appears in the public workflow.
        sys.exit("review: incomplete")
