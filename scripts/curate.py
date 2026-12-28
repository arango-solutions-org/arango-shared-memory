#!/usr/bin/env python3
"""Curate shared memory: propose what to retire, and retire only what a human ticked.

The corpus only grows. Nothing merges or retires a memory unless someone asks, and a
memory nobody uses still competes for the top eight results of every search. But
"never used" is the wrong test on its own: on 2026-12-27, 191 of 363 live memories
had never been applied, and 131 of those were under 60 days old -- too young to have
had a chance. So this script judges a memory by its EXPOSURE, which search_log
records: how many searches returned it, against how often anyone applied it.

Signals (thresholds are flags):

  failing      applied and recorded 'failed' at least as often as 'worked'.
               Wrong advice is worse than no advice; no age requirement.
  passed over  never applied, older than --min-age days (60), and returned by at
               least --passed-over searches (5). People keep seeing it and keep
               choosing something else.
  unreachable  never applied, older than --unreachable-age days (90), and no search
               has ever returned it. Nothing finds it, so it helps no one.

Anything else is left alone, and the report says how many memories were too young
to judge, so a short candidate list is not mistaken for a healthy corpus.

The report also lists the capture queues (.pattern-capture-queue/) waiting in local
checkouts. Their triage needs judgement, so it stays with /pattern-save in each
project; the report only makes the backlog visible.

NOTHING IS CHANGED WITHOUT A TICK AND --yes. The report is markdown with a checkbox
per candidate. --apply reads the ticked lines, RECOMPUTES the candidates, and retires
only keys that are still candidates -- a memory applied since the report was written
is skipped and named. Without --yes it is a dry run. Applying a report is also the
review: candidates left unticked are recorded as kept (curation_kept_at) and are not
proposed again for --keep-days (180), and a restored memory counts as kept.

Retiring is the bi-temporal invalidation the server already uses for superseded
memories: superseded=true (the flag the default search filters on), valid_to,
invalidated_by=<batch>, invalidation_reason. Nothing is deleted, and
pattern-search(as_of=...) still sees it. The prior values are stashed on the
document, so --restore <batch> --yes puts a whole batch back exactly, and the
restore command is printed before anything is written.

Usage (via the MCP server's venv, which has python-arango):
    cd ~/code/arango-solutions-mcp-server
    .venv/bin/python ~/code/arango-shared-memory/scripts/curate.py            # report
    .venv/bin/python .../curate.py --apply <report.md> [--yes]               # retire ticked
    .venv/bin/python .../curate.py --restore <batch> [--yes]                 # undo a batch
Options:
    --report-dir DIR     where reports go (default ~/.arango-shared-memory/curation)
    --code-root DIR      where to look for checkouts' capture queues (default ~/code)
    --min-age N          --passed-over N     --unreachable-age N     --keep-days N
Exit: 0 ok · 1 failure · 2 python-arango missing.
"""

from __future__ import annotations

import glob
import json
import os
import re
import secrets
import sys
from datetime import datetime, timezone

SERVER_ID = "arangodb-memory-mcp"
MIN_AGE, PASSED_OVER, UNREACHABLE_AGE = 60, 5, 90
SIGNAL_ORDER = ("failing", "passed over", "unreachable")
# A candidate a human reviewed and kept is not proposed again for this long. Without
# it the same unticked lines return every week, and a list that repeats itself is a
# list people stop reading -- which hides the new candidates it was built to show.
KEEP_DAYS = 180


# ------------------------------------------------------------------ pure logic
def parse_time(s: str | None) -> datetime | None:
    if not s:
        return None
    try:
        t = datetime.fromisoformat(s.replace("Z", "+00:00"))
    except ValueError:
        return None
    # Older writers stored created_at without an offset; every writer used UTC.
    return t if t.tzinfo else t.replace(tzinfo=timezone.utc)


def age_days(mem: dict, now: datetime) -> int | None:
    t = parse_time(mem.get("created_at"))
    return None if t is None else (now - t).days


def is_live(mem: dict) -> bool:
    return mem.get("superseded") is not True and mem.get("valid_to") is None


def never_applied(mem: dict) -> bool:
    # A 'failed' apply is not checked here: classify() turns any memory with failures
    # and no more successes into "failing" before it asks this question.
    return not ((mem.get("usage_count") or 0) or (mem.get("applied_worked") or 0))


def kept_recently(mem: dict, now: datetime, keep_days: int = KEEP_DAYS) -> bool:
    t = parse_time(mem.get("curation_kept_at"))
    return t is not None and (now - t).days < keep_days


def classify(mem: dict, shown: int, now: datetime, min_age: int = MIN_AGE,
             passed_over: int = PASSED_OVER, unreachable_age: int = UNREACHABLE_AGE,
             keep_days: int = KEEP_DAYS):
    """The retirement signal for one memory, or None to leave it alone."""
    if not is_live(mem) or kept_recently(mem, now, keep_days):
        return None
    failed, worked = mem.get("applied_failed") or 0, mem.get("applied_worked") or 0
    if failed and failed >= worked:
        return "failing"
    if not never_applied(mem):
        return None
    age = age_days(mem, now)
    if age is None:
        return None  # no birth date: cannot tell young from old, so do not judge
    if age >= min_age and shown >= passed_over:
        return "passed over"
    if age >= unreachable_age and shown == 0:
        return "unreachable"
    return None


def candidates(mems: list[dict], shown: dict, now: datetime, **thresholds) -> list[dict]:
    out = []
    for m in mems:
        sig = classify(m, shown.get(m["_key"], 0), now, **thresholds)
        if sig:
            out.append({**m, "signal": sig, "shown": shown.get(m["_key"], 0),
                        "age": age_days(m, now)})
    out.sort(key=lambda c: (SIGNAL_ORDER.index(c["signal"]), -c["shown"], c["_key"]))
    return out


def too_young(mems: list[dict], now: datetime, min_age: int = MIN_AGE) -> int:
    """Never applied, but too new for absence of use to mean anything."""
    return sum(1 for m in mems if is_live(m) and never_applied(m)
               and (age_days(m, now) or 0) < min_age)


def scan_capture_queues(code_root: str, now: datetime) -> list[dict]:
    rows = []
    for qdir in sorted(glob.glob(os.path.join(code_root, "*", ".pattern-capture-queue"))):
        files = sorted(glob.glob(os.path.join(qdir, "*.json")))
        if not files:
            continue
        n = 0
        for f in files:
            try:
                with open(f) as fh:
                    n += len(json.load(fh).get("candidates") or [])
            except (OSError, ValueError, AttributeError):
                pass  # unreadable file: still counted as a file waiting
        oldest = min(os.path.getmtime(f) for f in files)
        rows.append({"project": os.path.basename(os.path.dirname(qdir)), "files": len(files),
                     "candidates": n,
                     "oldest_days": (now - datetime.fromtimestamp(oldest, timezone.utc)).days})
    rows.sort(key=lambda r: (-r["oldest_days"], r["project"]))
    return rows


def _one_line(s: str | None, n: int = 140) -> str:
    s = " ".join((s or "").split()).replace("`", "'")
    return s if len(s) <= n else s[: n - 1] + "…"


def render_report(cands: list[dict], queues: list[dict], young: int, live: int,
                  now: datetime, report_path: str, thresholds: dict) -> str:
    day = now.strftime("%Y-%m-%d")
    out = [f"# Memory curation — {day}", "",
           f"Generated {now.strftime('%Y-%m-%dT%H:%M:%SZ')} by `scripts/curate.py`. "
           "**Nothing has been changed.**", "",
           f"Live memories: {live}. Retirement candidates: {len(cands)}. "
           f"Never applied but younger than {thresholds['min_age']} days, so not judged: "
           f"{young}.", "",
           "## Retirement candidates", "",
           "Tick (`[x]`) each memory to retire, then run:", "",
           "```",
           f".venv/bin/python ~/code/arango-shared-memory/scripts/curate.py --apply {report_path}",
           "```", "",
           "That is a dry run; add `--yes` to write. Retiring closes the memory's validity and "
           "drops it from search. It is not deleted, and the batch can be restored with one "
           "command, which `--apply` prints before it writes.", "",
           f"**Applying the report is the review.** Candidates you leave unticked are recorded as "
           f"kept and not proposed again for {thresholds['keep_days']} days, so only apply a "
           "report you have read to the end.", ""]
    if not cands:
        out += ["_No candidates._", ""]
    for sig in SIGNAL_ORDER:
        group = [c for c in cands if c["signal"] == sig]
        if not group:
            continue
        out += [f"### {sig.capitalize()} ({len(group)})", ""]
        for c in group:
            applied = ""
            if sig == "failing":
                applied = (f", worked {c.get('applied_worked') or 0}, "
                           f"failed {c.get('applied_failed') or 0}")
            out.append(
                f"- [ ] `{c['_key']}` — shown {c['shown']}×{applied}, {c['age']}d old, "
                f"{c.get('memory_type') or 'pattern'}/{c.get('problem_category') or '?'}, "
                f"importance {c.get('importance', '?')} — {_one_line(c.get('problem_description'))}")
        out.append("")
    out += ["## Capture queues waiting for triage", ""]
    if not queues:
        out += ["_None._", ""]
    else:
        out += ["Triage each with `/pattern-save` in that project (Phase 0a). They need "
                "judgement, so nothing here acts on them.", "",
                "| project | files | candidates | oldest |", "|---|---:|---:|---:|"]
        out += [f"| {q['project']} | {q['files']} | {q['candidates']} | {q['oldest_days']}d |"
                for q in queues]
        out.append("")
    return "\n".join(out)


TICK = re.compile(r"^\s*[-*]\s*\[[xX]\]\s*`([^`]+)`")
UNTICKED = re.compile(r"^\s*[-*]\s*\[ \]\s*`([^`]+)`")


def _keys(text: str, pattern: re.Pattern) -> list[str]:
    seen, keys = set(), []
    for line in text.splitlines():
        m = pattern.match(line)
        if m and m.group(1) not in seen:
            seen.add(m.group(1))
            keys.append(m.group(1))
    return keys


def parse_ticked(text: str) -> list[str]:
    return _keys(text, TICK)


def parse_unticked(text: str) -> list[str]:
    ticked = set(parse_ticked(text))
    return [k for k in _keys(text, UNTICKED) if k not in ticked]


def report_path(out_dir: str, now: datetime) -> str:
    """Today's report path -- never one a human has already started ticking."""
    base = os.path.join(out_dir, now.strftime("%Y-%m-%d"))
    path, n = base + ".md", 1
    while os.path.exists(path):
        with open(path) as f:
            if not parse_ticked(f.read()):
                return path  # an untouched report is safe to regenerate
        n += 1
        path = f"{base}-{n}.md"
    return path


def plan_apply(ticked: list[str], current: list[dict]) -> tuple[list[dict], list[str]]:
    """Retire only ticked keys that are STILL candidates; name the rest."""
    by_key = {c["_key"]: c for c in current}
    return ([by_key[k] for k in ticked if k in by_key],
            [k for k in ticked if k not in by_key])


# ------------------------------------------------------------------------- AQL
# Live memories plus how many searches returned each one. Exposure is computed in
# the database so the 3k-row search log never crosses the wire.
LOAD_AQL = """
LET shown = MERGE(FOR s IN search_log FOR k IN (s.result_keys || [])
                    COLLECT key = k WITH COUNT INTO n RETURN {[key]: n})
LET mems = (FOR p IN shared_patterns FILTER p.superseded != true AND p.valid_to == null
  RETURN KEEP(p, "_key", "created_at", "usage_count", "applied_worked", "applied_failed",
              "superseded", "valid_to", "memory_type", "problem_category", "importance",
              "project_id", "problem_description", "curation_kept_at"))
RETURN {shown, mems}
"""

# Rechecks liveness at write time, and stashes exactly what it overwrites.
RETIRE_AQL = """
FOR c IN @cands
  LET p = DOCUMENT("shared_patterns", c.k)
  FILTER p != null AND p.superseded != true AND p.valid_to == null
  UPDATE p WITH {
    retired_prior: { superseded: p.superseded, superseded_by: p.superseded_by,
                     valid_to: p.valid_to, invalidated_by: p.invalidated_by,
                     invalidation_reason: p.invalidation_reason },
    retired_batch: @batch, retired_at: @now, retired_signal: c.sig,
    superseded: true, valid_to: @now, invalidated_by: @batch,
    invalidation_reason: CONCAT("retired by curation: ", c.sig)
  } IN shared_patterns
  RETURN NEW._key
"""

RESTORE_AQL = """
FOR p IN shared_patterns
  FILTER p.retired_batch == @batch AND p.invalidated_by == @batch
  UPDATE p WITH MERGE(p.retired_prior, {
    retired_prior: null, retired_batch: null, retired_at: null, retired_signal: null,
    restored_from_batch: @batch, restored_at: @now, curation_kept_at: @now }) IN shared_patterns
  RETURN NEW._key
"""

# Applying a report is the review: what was left unticked was looked at and kept.
KEEP_AQL = """
FOR k IN @keys
  LET p = DOCUMENT("shared_patterns", k)
  FILTER p != null AND p.superseded != true AND p.valid_to == null
  UPDATE p WITH { curation_kept_at: @now } IN shared_patterns
  RETURN NEW._key
"""


# ------------------------------------------------------------------ plumbing
def _arg(flag: str, default: str = "") -> str:
    for i, a in enumerate(sys.argv):
        if a == flag and i + 1 < len(sys.argv):
            return sys.argv[i + 1]
        if a.startswith(flag + "="):
            return a.split("=", 1)[1]
    return default


def _from_mcp_config(key: str):
    for path in ["~/.cursor/mcp.json", "~/.claude.json"]:
        p = os.path.expanduser(path)
        if not os.path.exists(p):
            continue
        try:
            with open(p) as f:
                env = json.load(f)["mcpServers"][SERVER_ID]["env"]
            if key in env:
                return env[key]
        except (KeyError, json.JSONDecodeError, OSError):
            continue
    return None


def resolve(key: str, default: str = "") -> str:
    return os.environ.get(key) or _from_mcp_config(key) or default


def connect():
    from arango import ArangoClient
    hosts = resolve("ARANGO_HOSTS", "http://localhost:8529")
    return ArangoClient(hosts=hosts.split(",")[0].strip()).db(
        resolve("ARANGO_DEFAULT_DB_NAME", "memory"),
        username=resolve("ARANGO_ROOT_USERNAME", "root"),
        password=resolve("ARANGO_ROOT_PASSWORD", ""), verify=True)


def load(db, now, thresholds):
    row = next(iter(db.aql.execute(LOAD_AQL)))
    mems, shown = row["mems"], row["shown"]
    return mems, candidates(mems, shown, now, **thresholds)


def main() -> int:
    try:
        import arango  # noqa: F401
    except ModuleNotFoundError:
        sys.stderr.write("error: python-arango missing — run via the MCP server's venv:\n"
                         "  cd ~/code/arango-solutions-mcp-server && .venv/bin/python "
                         "~/code/arango-shared-memory/scripts/curate.py\n")
        return 2
    now = datetime.now(timezone.utc)
    stamp = now.strftime("%Y-%m-%dT%H:%M:%SZ")
    thresholds = {"min_age": int(_arg("--min-age", str(MIN_AGE))),
                  "passed_over": int(_arg("--passed-over", str(PASSED_OVER))),
                  "unreachable_age": int(_arg("--unreachable-age", str(UNREACHABLE_AGE))),
                  "keep_days": int(_arg("--keep-days", str(KEEP_DAYS)))}
    confirmed = "--yes" in sys.argv
    db = connect()

    batch = _arg("--restore")
    if batch:
        if not confirmed:
            n = next(iter(db.aql.execute(
                "RETURN LENGTH(FOR p IN shared_patterns FILTER p.retired_batch == @b "
                "AND p.invalidated_by == @b RETURN 1)", bind_vars={"b": batch})))
            print(f"would restore {n} memory(ies) from batch {batch} — add --yes to write")
            return 0
        keys = list(db.aql.execute(RESTORE_AQL, bind_vars={"batch": batch, "now": stamp}))
        print(f"restored {len(keys)} memory(ies) from batch {batch}")
        return 0

    report = _arg("--apply")
    if report:
        with open(os.path.expanduser(report)) as f:
            text = f.read()
        _, current = load(db, now, thresholds)
        retire, skipped = plan_apply(parse_ticked(text), current)
        keep, _ = plan_apply(parse_unticked(text), current)
        for k in skipped:
            print(f"  skip {k}: no longer a candidate (applied, retired or changed since)")
        for c in retire:
            print(f"  retire {c['_key']} ({c['signal']})")
        if keep:
            print(f"  keep {len(keep)} unticked candidate(s): not proposed again for "
                  f"{thresholds['keep_days']} days")
        if not retire and not keep:
            print("nothing left to retire or keep")
            return 0
        if not confirmed:
            print(f"\ndry run: {len(retire)} would be retired, {len(keep)} kept "
                  "— add --yes to write")
            return 0
        if retire:
            batch = f"curation-{now.strftime('%Y%m%dT%H%M%SZ')}-{secrets.token_hex(3)}"
            print(f"\nto undo this batch:\n  .venv/bin/python "
                  f"~/code/arango-shared-memory/scripts/curate.py --restore {batch} --yes\n")
            done = list(db.aql.execute(RETIRE_AQL, bind_vars={
                "cands": [{"k": c["_key"], "sig": c["signal"]} for c in retire],
                "batch": batch, "now": stamp}))
            print(f"retired {len(done)} memory(ies) as batch {batch}")
        if keep:
            kept = list(db.aql.execute(KEEP_AQL, bind_vars={
                "keys": [c["_key"] for c in keep], "now": stamp}))
            print(f"kept {len(kept)} memory(ies)")
        return 0

    mems, cands = load(db, now, thresholds)
    queues = scan_capture_queues(os.path.expanduser(_arg("--code-root", "~/code")), now)
    out_dir = os.path.expanduser(_arg("--report-dir", "~/.arango-shared-memory/curation"))
    os.makedirs(out_dir, exist_ok=True)
    path = report_path(out_dir, now)
    text =render_report(cands, queues, too_young(mems, now, thresholds["min_age"]),
                         len(mems), now, path, thresholds)
    with open(path, "w") as f:
        f.write(text + "\n")
    counts = {s: sum(1 for c in cands if c["signal"] == s) for s in SIGNAL_ORDER}
    print(f"curation report: {path}")
    print("  candidates: " + ", ".join(f"{s} {n}" for s, n in counts.items())
          + f"; capture queues waiting: {sum(q['files'] for q in queues)} file(s) "
            f"in {len(queues)} checkout(s)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
