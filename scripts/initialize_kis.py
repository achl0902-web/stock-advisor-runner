"""Create the private auth state once; no market-data collection or publication."""
from datetime import datetime, timedelta, timezone
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile

# -I omits script directory. Import only the checked-in sibling modules.
HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import publish as p

WORKFLOW = p.PROJECT + "-runner/.github/workflows/initialize-kis-state.yml@refs/heads/main"
KST_INPUT = re.compile(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\+09:00", re.ASCII)


def require_dispatch(env):
    p.check(env.get("GITHUB_REPOSITORY") == p.PROJECT + "-runner"
            and env.get("GITHUB_REF") == "refs/heads/main"
            and env.get("GITHUB_WORKFLOW_REF") == WORKFLOW
            and env.get("GITHUB_EVENT_NAME") == "workflow_dispatch"
            and env.get("GITHUB_ACTOR") == p.OWNER and env.get("GITHUB_TRIGGERING_ACTOR") == p.OWNER
            and env.get("GITHUB_RUN_ATTEMPT") == "1"
            and env.get("PUBLICATION_MODE") == "kis-bootstrap" and env.get("RUNNER_DEBUG", "0") == "0")


def validate_attempt(value):
    p.check(KST_INPUT.fullmatch(value))
    dt = datetime.fromisoformat(value)
    p.check(dt.utcoffset() == timedelta(hours=9) and dt <= datetime.now(timezone.utc))
    return dt.isoformat()


def seal_in_venv(root, at, mode):
    work = p.runtime(root)
    env = dict(p.clean_env(), HOME=str(work / "home"))
    for name in ("KIS_APP_KEY", "KIS_APP_SECRET"):
        env[name] = os.environ[name]
    # Fixed local encoders; neither child can contact the provider.
    result = subprocess.run(
        [str(work / "venv/bin/python"), "-I", "-B", str(Path(__file__).resolve()),
         "--seal" if mode == "baseline" else "--reserve-recovery"],
        input=at.encode("ascii"), env=env, cwd=root, timeout=20, check=True,
        stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    return p.encrypted(result.stdout.decode("ascii"))


def seed(root, pin, source, data, reader, writer, at, mode="baseline"):
    p.check(mode in ("baseline", "recover") and p.SHA.fullmatch(pin))
    p.git(root, "init", "-q", "-b", "main")
    p.check(not p.head(root, data, p.AUTH_BRANCH, writer))
    p.check(p.head(root, source, "main", reader) == pin)
    p.git(root, "fetch", "--no-tags", "--depth=1", source, "refs/heads/main", token=reader)
    p.check(p.git(root, "rev-parse", "FETCH_HEAD") == pin)
    p.git(root, "checkout", "--detach", pin)
    p.requires_external_auth(root)
    p.prepare(root)
    ciphertext = seal_in_venv(root, validate_attempt(at), mode)
    p.check(p.head(root, source, "main", reader) == pin)
    blob = p.git(root, "hash-object", "-w", "--stdin", input=ciphertext.encode("ascii"))
    p.check(p.SHA.fullmatch(blob))
    tree = p.git(root, "mktree", input=f"100644 blob {blob}\t{p.AUTH_FILE}\n".encode("ascii"))
    commit = p.git(root, "commit-tree", tree, "-m", "Initialize private authentication baseline")
    # Empty expectation is creation-only: an existing, possibly concurrent,
    # reservation or verified token is never replaced, cleared, or imported.
    p.git(root, "push", "--atomic", "--force-with-lease=" + p.AUTH_REF + ":",
          data, commit + ":" + p.AUTH_REF, token=writer)
    p.check(p.head(root, data, p.AUTH_BRANCH, writer) == commit)
    if mode == "recover":
        # No recovery call is reachable before exact create-only CAS confirmation.
        p.check(p.head(root, source, "main", reader) == pin)
        ready = p.helper(root, "recover", ciphertext)
        encrypted = p.encrypted(ready["state"])
        cache = p.encrypted(ready["cache"])
        p.check(p.helper(root, "plan", encrypted) == {"decision": "reuse", "cache": cache})
        p.write_auth(root, data, writer, commit, encrypted)


def main():
    os.umask(0o077)
    e = os.environ
    require_dispatch(e)
    reader, writer = e["SOURCE_READ"], e["DATA_WRITE"]
    p.check(reader and writer and reader != writer)
    mode = e["KIS_INITIALIZE_MODE"]
    p.check(mode in ("baseline", "recover"))
    at = validate_attempt(e["LATEST_VERIFIED_ATTEMPT_KST"])
    source = p.endpoint(p.PROJECT, reader)
    data = p.endpoint(p.PROJECT + "-data", writer)
    with tempfile.TemporaryDirectory() as tmp:
        seed(Path(tmp), e["APPROVED_SHA"], source, data, reader, writer, at, mode)
    return mode


if __name__ == "__main__":
    try:
        if sys.argv[1:] in (["--seal"], ["--reserve-recovery"]):
            from kis_state import make_baseline, make_recovery_reservation
            at = validate_attempt(sys.stdin.read(32))
            key, secret = (os.environ[name] for name in ("KIS_APP_KEY", "KIS_APP_SECRET"))
            p.check(key and secret)
            encoder = make_baseline if sys.argv[1] == "--seal" else make_recovery_reservation
            sys.stdout.write(encoder(at, key, secret))
        else:
            p.check(len(sys.argv) == 1)
            mode = main()
            if mode == "baseline":
                print("Private authentication baseline created. No KIS token requested.")
            else:
                print("Private authentication state saved after one KIS recovery request.")
    except Exception:
        sys.exit("Private KIS state not confirmed. Do not retry a recovery request.")
