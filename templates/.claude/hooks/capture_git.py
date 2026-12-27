"""Mine new commit subjects into a shadow queue. Never writes a shared memory.

The Stop hook calls this after the transcript miner. Subjects and bodies since
the last mined SHA go to .pattern-capture-git/, which the session digest does
not count. Paths touched are recorded. The diff is not. /pattern-save is still
the only writer, and saved_by is the person who triages, so the committer is
not stored.

The first run in a repository stamps HEAD and queues nothing. Existing history
is not backfilled. The stamp is a short list of mined tips, newest first, one
SHA per line (a single-line stamp from before is a one-tip list). A later run
mines HEAD --not <tips>, at most MAX_COMMITS of them, and leaves the rest for
the next stop.

A list rather than one SHA, so a rewrite cannot stall the miner. With a single
stamp that had to be an ancestor of HEAD, an amend, a rebase or a squash merge
(this org's merge style) left the stamp off HEAD's line for good, and nothing
was queued again until git gc dropped the old commit: the feature switched
itself off after the first merged PR. Now the commits a rewrite produced are
mined, except those whose patch was already mined under an old SHA (git's
--cherry-pick, against the newest tip), so a rebase does not re-queue a branch
and a message-only amend queues nothing.

History unrelated to every tip (an orphan branch), or more than UNRELATED_LIMIT
new commits at once (a long-diverged branch), is not dumped into the queue:
HEAD is added as a tip without mining, and the older tips are kept, so going
back to the line we were mining carries on from where it stopped. Tips whose
commit is gone are dropped; if none is left, HEAD is stamped as on a first run.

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
MAX_TIPS = 20
UNRELATED_LIMIT = 200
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


def _read_tips(cwd):
    """Mined tips, newest first. Empty when there is no usable stamp."""
    try:
        with open(_stamp_path(cwd), encoding="utf-8") as fh:
            lines = fh.read().split()
    except OSError:
        return []
    tips = []
    for sha in lines:
        if re.fullmatch(r"[0-9a-fA-F]{7,64}", sha) and sha not in tips:
            tips.append(sha)
    return tips


def _write_tips(cwd, tips):
    ensure_private_dir(os.path.join(cwd, QUEUE_DIR))
    path = _stamp_path(cwd)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        fh.write("".join(sha + "\n" for sha in tips[:MAX_TIPS]))
    os.replace(tmp, path)


def _next_tips(cwd, newest, covered, tips):
    """``newest`` first, then the other tips that are not its ancestors.

    ``covered`` are commits this run mined or skipped. ``merge-base
    --independent`` drops every one that another reaches, so a run that got
    through all of HEAD's new commits leaves HEAD in place of the old tip on
    its line. If git fails, the full list is kept: a longer list costs a
    little, a lost tip re-mines.
    """
    candidates = [newest] + [sha for sha in covered + tips if sha != newest]
    out = _git(cwd, "merge-base", "--independent", *candidates)
    keep = set(out.split()) if out is not None else set(candidates)
    return [sha for sha in candidates if sha in keep]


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
    """Queue commits no mined tip reaches. Returns 0. Writes nothing on failure."""
    cwd = cwd or os.getcwd()
    head = _git(cwd, "rev-parse", "HEAD")
    if head is None:
        return 0
    head = head.strip()
    tips = _read_tips(cwd)
    live = [sha for sha in tips if _git(cwd, "cat-file", "-e", f"{sha}^{{commit}}") is not None]
    if not live:
        try:
            _write_tips(cwd, [head])
        except OSError:
            pass
        return 0
    if head in live:
        return 0
    if _git(cwd, "merge-base", "HEAD", *live) is None:
        # No history in common with anything mined: note HEAD, mine nothing.
        try:
            _write_tips(cwd, [head] + live)
        except OSError:
            pass
        return 0
    count = _git(cwd, "rev-list", "--count", "HEAD", "--not", *live)
    if count is None:
        return 0
    count = int(count.strip() or 0)
    if count == 0:
        return 0
    if count > UNRELATED_LIMIT:
        try:
            _write_tips(cwd, [head] + live)
        except OSError:
            pass
        return 0
    listed = _git(cwd, "rev-list", "--reverse", "--topo-order", "HEAD", "--not", *live)
    if listed is None:
        return 0
    ordered = [line.strip() for line in listed.splitlines() if line.strip()]

    # HEAD is off every mined line (an amend, a rebase, a squash merge, a
    # branch switch): skip what was already mined under another SHA, comparing
    # patches with the newest tip that shares history with HEAD. If patch ids
    # cannot be computed in time, mine everything rather than stall.
    fresh, since = None, live[0]
    if not any(_git(cwd, "merge-base", "--is-ancestor", sha, "HEAD") is not None for sha in live):
        since = next((sha for sha in live if _git(cwd, "merge-base", sha, "HEAD") is not None), since)
        out = _git(cwd, "rev-list", "--right-only", "--cherry-pick", f"{since}...HEAD")
        if out is not None:
            fresh = set(out.split())

    recorded, covered, last = [], [], None
    for sha in ordered:
        if fresh is not None and sha not in fresh:
            covered.append(sha)
            continue
        if len(recorded) >= MAX_COMMITS:
            break
        candidate = _candidate(cwd, sha)
        if candidate is None:
            break
        recorded.append(candidate)
        covered.append(sha)
        last = sha
    if not covered:
        return 0
    finished = covered[-1] == ordered[-1]
    try:
        if recorded:
            payload = {
                "source": "git",
                "since": since,
                "until": last,
                "generated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                "note": "Subjects and bodies of commits not mined before. "
                        "Paths touched, not the diff. Review with /pattern-save, then "
                        "delete this file. The session digest does not count this directory. "
                        "saved_by is the person who triages, not the commit author.",
                "candidates": recorded,
            }
            ensure_private_dir(os.path.join(cwd, QUEUE_DIR))
            path = os.path.join(cwd, QUEUE_DIR, f"{last}.json")
            tmp = path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as fh:
                json.dump(payload, fh, indent=2)
            os.replace(tmp, path)
        newest = head if finished else covered[-1]
        _write_tips(cwd, _next_tips(cwd, newest, [] if finished else covered, live))
    except OSError:
        return 0
    return 0
