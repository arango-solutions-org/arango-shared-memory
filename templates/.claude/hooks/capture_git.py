"""Mine new commit subjects into a shadow queue. Never writes a shared memory.

The Stop hook calls this after the transcript miner. Subjects and bodies since
the last mined SHA go to .pattern-capture-git/, which the session digest does
not count. Paths touched are recorded. The diff is not. /pattern-save is still
the only writer, and saved_by is the person who triages, so the committer is
not stored.

The first run in a repository stamps HEAD and queues nothing. Existing history
is not backfilled. A later run walks only commits that descend from that stamp,
at most MAX_COMMITS of them, and leaves the rest for the next stop. A stamp
that is not an ancestor of HEAD is left where it is, so switching to an
unrelated branch does not dump that branch or forget the line of history we
were mining. A stamp whose commit is gone (a rebase that dropped it) is moved
to HEAD without mining.

Secrets are scrubbed before the file is written. A scrub failure stores a
marker. A git failure writes nothing and leaves the stamp, so the raw commit
message is never queued.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.realpath(__file__)))
from hook_paths import ensure_private_dir  # noqa: E402
from secret_scrub import scrub  # noqa: E402

QUEUE_DIR = ".pattern-capture-git"
STAMP_NAME = ".last-sha"
MAX_COMMITS = 20
SNIPPET = 280
MAX_PATHS = 20
GIT_TIMEOUT = 3


def _git(cwd, *args):
    try:
        out = subprocess.run(
            ["git", "-C", cwd, *args],
            capture_output=True,
            text=True,
            timeout=GIT_TIMEOUT,
            check=False,
            stdin=subprocess.DEVNULL,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if out.returncode != 0:
        return None
    return out.stdout


def _clean(text, limit=SNIPPET):
    try:
        text = scrub(text)
    except Exception:  # noqa: BLE001 — a scrub failure must not queue the raw text
        return "[REDACTED:scrub-error]"
    return re.sub(r"\s+", " ", text or "").strip()[:limit]


def _stamp_path(cwd):
    return os.path.join(cwd, QUEUE_DIR, STAMP_NAME)


def _read_stamp(cwd):
    try:
        with open(_stamp_path(cwd), encoding="utf-8") as fh:
            sha = fh.read().strip()
    except OSError:
        return None
    if re.fullmatch(r"[0-9a-fA-F]{7,64}", sha):
        return sha
    return None


def _write_stamp(cwd, sha):
    ensure_private_dir(os.path.join(cwd, QUEUE_DIR))
    path = _stamp_path(cwd)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        fh.write(sha + "\n")
    os.replace(tmp, path)


def _candidate(cwd, sha):
    raw = _git(cwd, "log", "-1", "--format=%s%x1e%b", sha)
    paths_raw = _git(cwd, "diff-tree", "--no-commit-id", "--name-only", "-r", "--root", sha)
    if raw is None or paths_raw is None:
        return None
    subject, _, body = raw.partition("\x1e")
    paths = [line.strip() for line in paths_raw.splitlines() if line.strip()]
    omitted = max(0, len(paths) - MAX_PATHS)
    evidence = {
        "sha": sha,
        "body": _clean(body),
        "paths": [_clean(path, 180) for path in paths[:MAX_PATHS]],
    }
    if omitted:
        evidence["paths_omitted"] = omitted
    return {
        "kind": "git-commit",
        "source": "git",
        "summary": _clean(subject, 200) or "(empty subject)",
        "evidence": evidence,
    }


def mine_repo(cwd=None):
    """Queue commits after the stamp. Returns 0. Writes nothing on failure."""
    cwd = cwd or os.getcwd()
    head = _git(cwd, "rev-parse", "HEAD")
    if head is None:
        return 0
    head = head.strip()
    stamp = _read_stamp(cwd)
    if stamp is None:
        try:
            _write_stamp(cwd, head)
        except OSError:
            return 0
        return 0
    if stamp == head:
        return 0
    if _git(cwd, "cat-file", "-e", f"{stamp}^{{commit}}") is None:
        try:
            _write_stamp(cwd, head)
        except OSError:
            return 0
        return 0
    if _git(cwd, "merge-base", "--is-ancestor", stamp, "HEAD") is None:
        return 0
    listed = _git(cwd, "rev-list", "--reverse", f"{stamp}..HEAD")
    if listed is None:
        return 0
    shas = [line.strip() for line in listed.splitlines() if line.strip()][:MAX_COMMITS]
    recorded = []
    last = None
    for sha in shas:
        candidate = _candidate(cwd, sha)
        if candidate is None:
            break
        recorded.append(candidate)
        last = sha
    if not recorded or last is None:
        return 0
    payload = {
        "source": "git",
        "since": stamp,
        "until": last,
        "generated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "note": "Commit subjects and bodies mined since the last stamped SHA. "
                "Paths touched, not the diff. Review with /pattern-save, then "
                "delete this file. The session digest does not count this directory. "
                "saved_by is the person who triages, not the commit author.",
        "candidates": recorded,
    }
    try:
        ensure_private_dir(os.path.join(cwd, QUEUE_DIR))
        path = os.path.join(cwd, QUEUE_DIR, f"{last}.json")
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, indent=2)
        os.replace(tmp, path)
        _write_stamp(cwd, last)
    except OSError:
        return 0
    return 0
