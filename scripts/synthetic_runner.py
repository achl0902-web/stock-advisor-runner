"""Synthetic hosted-runner smoke. No portfolio, vendor, or remote credentials."""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import subprocess
import tempfile

TARGETS = ("board", "kr", "us")
LABEL = "SYNTHETIC ONLY"


def require(condition, code):
    if not condition:
        # The code is an allowlisted static string, not a payload or credential.
        raise RuntimeError(code)


def collect(target, sequence):
    if target == "board":
        # Invented quantities and integer prices; this is not a portfolio engine.
        return {
            "target": target, "sequence": sequence, "fixture": True,
            "valuation": 2 * (100 + sequence) + 3 * (80 + sequence),
        }
    require(target in ("kr", "us"), "invalid-target")
    members = {
        "first": ["TEST-A", "TEST-B"],
        "second": ["TEST-A", "TEST-C"] if target == "us" else ["TEST-C"],
    }
    quotes = {s: (i - 1) * sequence for i, s in enumerate(sorted(set(sum(members.values(), []))))}
    return {
        "target": target, "sequence": sequence, "fixture": True,
        "distinct": len(quotes),
        "indexes": {
            key: {
                "members": len(ids),
                "up": sum(quotes[s] > 0 for s in ids),
                "flat": sum(quotes[s] == 0 for s in ids),
                "down": sum(quotes[s] < 0 for s in ids),
            } for key, ids in members.items()
        },
    }


def publishable(doc, current_sequence, target):
    if not doc.get("fixture") or doc.get("target") != target or doc["sequence"] <= current_sequence:
        return False
    if target == "board":
        return type(doc.get("valuation")) is int and doc["valuation"] > 0
    return doc.get("distinct") == 3 and doc.get("indexes", {}).keys() == {"first", "second"} and all(
        v["members"] == v["up"] + v["flat"] + v["down"] for v in doc["indexes"].values()
    )


def smoke(target):
    with tempfile.TemporaryDirectory(prefix="synthetic-runner-") as tmp:
        root = Path(tmp)
        source, sink = root / "writer.git", root / "receiver.git"
        # Only local file transport is enabled; no credentials can be read or used.
        env = {
            "PATH": os.environ.get("PATH", os.defpath),
            "HOME": tmp,
            "TZ": "UTC",
            "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_TERMINAL_PROMPT": "0", "LC_ALL": "C",
        }
        for path in (source, sink):
            subprocess.run(["git", "init", "-q", "--bare", str(path)], env=env, check=True)
        ref = f"refs/heads/fixture-{target}"

        def git(repo, *args, data=None):
            return subprocess.run(
                ["git", "-C", str(repo), "-c", "protocol.allow=never",
                 "-c", "protocol.file.allow=always",
                 "-c", "user.name=fixture-bot",
                 "-c", "user.email=fixture-bot@example.invalid", *args],
                input=data, capture_output=True, text=True, env=env,
            )

        def must(repo, *args, data=None):
            result = git(repo, *args, data=data)
            require(result.returncode == 0, "local-git-step-failed")
            return result.stdout.strip()

        def commit(doc):
            blob = must(source, "hash-object", "-w", "--stdin", data=json.dumps(doc, sort_keys=True))
            tree = must(source, "mktree", data=f"100644 blob {blob}\tsnapshot.json\n")
            return must(source, "commit-tree", tree, "-m", "synthetic snapshot")

        def push(new, expected):
            return git(source, "push", "-q", f"--force-with-lease={ref}:{expected}",
                       str(sink), f"{new}:{ref}").returncode

        first, fresh = collect(target, 1), collect(target, 2)
        require(publishable(first, 0, target), "fixture-v1-invalid")
        old = commit(first)
        require(push(old, "") == 0, "initial-push-failed")
        require(publishable(fresh, 1, target), "fixture-v2-invalid")
        invalid = dict(fresh, fixture=False)
        require(not publishable(invalid, 1, target), "invalid-published")
        require(must(sink, "rev-parse", ref) == old, "invalid-changed-ref")
        new = commit(fresh)
        require(push(new, old) == 0, "fresh-push-failed")
        require(not publishable(fresh, 2, target), "duplicate-published")
        require(not publishable(first, 2, target), "stale-published")
        require(push(commit(collect(target, 3)), old) != 0, "stale-lease-allowed")
        require(must(sink, "rev-parse", ref) == new, "stale-changed-ref")
        require(json.loads(must(sink, "show", f"{ref}:snapshot.json")) == fresh, "readback-mismatch")

    print(f"{LABEL}: {target}: verification, publication, readback and rollback guards passed")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--target", required=True, choices=(*TARGETS, "all"))
    target = parser.parse_args().target
    for workload in TARGETS if target == "all" else (target,):
        smoke(workload)


if __name__ == "__main__":
    main()
