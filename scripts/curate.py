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
  duplicate    the older of two live memories whose embeddings are at least --sim
               (0.90) cosine-similar. Proposed whatever its use: the newer copy
               carries the lesson. Until 2026-12-28 phase3_lifecycle.py demoted these
               unattended; one wrong pairing hid a memory nobody had looked at.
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
invalidated_by=<batch>, invalidation_reason, and importance 1 (PRD REQ-021). A
duplicate also gets superseded_by=<newer key> and a pattern_supersedes edge from the
newer copy, tagged with the batch. Nothing is deleted, and pattern-search(as_of=...)
still sees it. The prior values are stashed on the document, so --restore <batch>
--yes puts a whole batch back exactly (and removes the batch's edges), and the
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
    --sim X              cosine similarity for a duplicate (default 0.90)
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

# The quote scrubber lives with the hooks. This script does not vendor a second copy.
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                "..", "templates", ".claude", "hooks"))
from secret_scrub import memory_quote  # noqa: E402

SERVER_ID = "arangodb-memory-mcp"
SUP = "pattern_supersedes"
MIN_AGE, PASSED_OVER, UNREACHABLE_AGE, SIM = 60, 5, 90, 0.90
SIGNAL_ORDER = ("failing", "duplicate", "passed over", "unreachable")
EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)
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
             keep_days: int = KEEP_DAYS, duplicate_of: str | None = None):
    """The retirement signal for one memory, or None to leave it alone."""
    if not is_live(mem) or kept_recently(mem, now, keep_days):
        return None
    failed, worked = mem.get("applied_failed") or 0, mem.get("applied_worked") or 0
    if failed and failed >= worked:
        return "failing"
    if duplicate_of:
        return "duplicate"  # use does not protect it: the newer copy carries the lesson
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


def newer_older(a: dict, b: dict) -> tuple[dict, dict]:
    """(newer, older) by created_at. A tie is broken by key, so a pair always splits
    the same way and a report never proposes both halves of one pair."""
    ka = (parse_time(a.get("created_at")) or EPOCH, a["_key"])
    kb = (parse_time(b.get("created_at")) or EPOCH, b["_key"])
    return (a, b) if ka > kb else (b, a)


def duplicates(pairs, mems: list[dict], sim: float = SIM) -> dict:
    """{older key: {"by": newer key, "sim": s}} for every pair of LIVE memories at
    least `sim` similar. An older memory with several newer copies names the closest."""
    live = {m["_key"]: m for m in mems if is_live(m)}
    out = {}
    for a, b, s in pairs:
        if a == b or s < sim or a not in live or b not in live:
            continue
        new, old = newer_older(live[a], live[b])
        prev = out.get(old["_key"])
        if prev is None or s > prev["sim"]:
            out[old["_key"]] = {"by": new["_key"], "sim": s}
    return out


def candidates(mems: list[dict], shown: dict, now: datetime, dups: dict | None = None,
               **thresholds) -> list[dict]:
    dups = dups or {}
    desc = {m["_key"]: m.get("problem_description") for m in mems}
    out = []
    for m in mems:
        dup = dups.get(m["_key"]) or {}
        sig = classify(m, shown.get(m["_key"], 0), now, duplicate_of=dup.get("by"),
                       **thresholds)
        if sig:
            c = {**m, "signal": sig, "shown": shown.get(m["_key"], 0),
                 "age": age_days(m, now)}
            if sig == "duplicate":
                c.update(duplicate_of=dup["by"], sim=dup["sim"],
                         duplicate_desc=desc.get(dup["by"]))
            out.append(c)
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
                  now: datetime, report_path: str, thresholds: dict,
                  dup_note: str | None = None) -> str:
    day = now.strftime("%Y-%m-%d")
    out = [f"# Memory curation — {day}", "",
           f"Generated {now.strftime('%Y-%m-%dT%H:%M:%SZ')} by `scripts/curate.py`. "
           "**Nothing has been changed.**", "",
           f"Live memories: {live}. Retirement candidates: {len(cands)}. "
           f"Never applied but younger than {thresholds['min_age']} days, so not judged: "
           f"{young}.", ""]
    if dup_note:
        out += [f"Duplicate check {dup_note}, so no duplicates are proposed.", ""]
    out += ["## Retirement candidates", "",
            "Tick (`[x]`) each memory to retire, then run:", "",
            "```",
            f".venv/bin/python ~/code/arango-shared-memory/scripts/curate.py --apply {report_path}",
            "```", "",
            "That is a dry run; add `--yes` to write. Retiring closes the memory's validity and "
            "drops it from search. It is not deleted, and the batch can be restored with one "
            "command, which `--apply` prints before it writes. A ticked duplicate is "
            "retired as superseded by its newer copy, so read both descriptions first.", "",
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
            dup = ""
            if sig == "duplicate":
                dup = f"duplicate of `{c['duplicate_of']}` (similarity {c['sim']:.3f}), "
            out.append(
                f"- [ ] `{c['_key']}` — {dup}shown {c['shown']}×{applied}, {c['age']}d old, "
                f"{c.get('memory_type') or 'pattern'}/{c.get('problem_category') or '?'}, "
                f"importance {c.get('importance', '?')} — {_one_line(c.get('problem_description'))}")
            if sig == "duplicate":
                out.append(f"  - newer: {_one_line(c.get('duplicate_desc'))}")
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


def ekey(a: str, b: str) -> str:
    return re.sub(r"[^A-Za-z0-9_-]", "-", f"{a}__{b}")[:250]


def _quote_text(doc) -> dict:
    if not isinstance(doc, dict):
        return {}
    return {name: doc.get(name)
            for name in ("solution_summary", "problem_description", "why", "how_to_apply")
            if isinstance(doc.get(name), str)}


def supersede_edge(new_k: str, old_k: str, sim: float, newer_doc) -> dict:
    """The pattern_supersedes document: newer → older, with a scrubbed quote."""
    return {
        "_key": ekey(new_k, old_k),
        "_from": f"shared_patterns/{new_k}",
        "_to": f"shared_patterns/{old_k}",
        "sim": round(float(sim), 4),
        **memory_quote(_quote_text(newer_doc), new_k),
    }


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
                     invalidation_reason: p.invalidation_reason,
                     importance: p.importance, importance_original: p.importance_original },
    retired_batch: @batch, retired_at: @now, retired_signal: c.sig,
    superseded: true, superseded_by: c.by, valid_to: @now, invalidated_by: @batch,
    invalidation_reason: CONCAT("retired by curation: ", c.sig),
    importance_original: p.importance_original != null ? p.importance_original : p.importance,
    importance: 1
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

# A supersede edge for each retired duplicate, tagged so its batch's restore removes
# it. An edge that already exists (an earlier explicit supersede) is left alone and
# untagged, so a restore never removes what this batch did not create.
EDGE_AQL = """
FOR e IN @edges
  FILTER DOCUMENT(CONCAT("pattern_supersedes/", e._key)) == null
  INSERT MERGE(e, { curation_batch: @batch }) INTO pattern_supersedes
  RETURN NEW._key
"""

UNEDGE_AQL = """
FOR e IN pattern_supersedes
  FILTER e.curation_batch == @batch
  REMOVE e IN pattern_supersedes
  RETURN OLD._key
"""

# Near-duplicates: each live memory's nearest neighbours by the vector index. The
# neighbours' liveness is checked in duplicates(), not here, because a FILTER before
# the vector SORT keeps the index from being used.
EMBEDDINGS_AQL = """
FOR p IN shared_patterns
  FILTER p.embedding != null AND p.superseded != true AND p.valid_to == null
  RETURN { k: p._key, e: p.embedding }
"""

NEIGHBOURS_AQL = """
FOR q IN shared_patterns
  LET s = APPROX_NEAR_COSINE(q.embedding, @vec)
  SORT s DESC LIMIT 6
  RETURN { k: q._key, s: s }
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


def near_pairs(db):
    """(pairs, None), or (None, why) when there is no vector index to ask."""
    from arango.exceptions import AQLQueryExecuteError
    pairs = []
    try:
        for row in db.aql.execute(EMBEDDINGS_AQL):
            for nb in db.aql.execute(NEIGHBOURS_AQL, bind_vars={"vec": row["e"]}):
                pairs.append((row["k"], nb["k"], nb["s"]))
    except AQLQueryExecuteError as exc:
        why = str(exc.error_message or exc).split(". ")[0]  # the server appends a plan dump
        return None, f"skipped: {why}"
    return pairs, None


def load(db, now, thresholds, sim=SIM):
    row = next(iter(db.aql.execute(LOAD_AQL)))
    mems, shown = row["mems"], row["shown"]
    pairs, note = near_pairs(db)
    dups = duplicates(pairs or [], mems, sim)
    return mems, candidates(mems, shown, now, dups, **thresholds), note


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
    sim = float(_arg("--sim", str(SIM)))
    confirmed = "--yes" in sys.argv
    db = connect()

    batch = _arg("--restore")
    if batch:
        has_sup = db.has_collection(SUP)
        if not confirmed:
            n = next(iter(db.aql.execute(
                "RETURN LENGTH(FOR p IN shared_patterns FILTER p.retired_batch == @b "
                "AND p.invalidated_by == @b RETURN 1)", bind_vars={"b": batch})))
            e = next(iter(db.aql.execute(
                f"RETURN LENGTH(FOR e IN {SUP} FILTER e.curation_batch == @b RETURN 1)",
                bind_vars={"b": batch}))) if has_sup else 0
            print(f"would restore {n} memory(ies) and remove {e} supersede edge(s) from "
                  f"batch {batch} — add --yes to write")
            return 0
        keys = list(db.aql.execute(RESTORE_AQL, bind_vars={"batch": batch, "now": stamp}))
        gone = list(db.aql.execute(UNEDGE_AQL, bind_vars={"batch": batch})) if has_sup else []
        print(f"restored {len(keys)} memory(ies) and removed {len(gone)} supersede edge(s) "
              f"from batch {batch}")
        return 0

    report = _arg("--apply")
    if report:
        with open(os.path.expanduser(report)) as f:
            text = f.read()
        _, current, note = load(db, now, thresholds, sim)
        if note:
            print(f"  duplicate check {note} — ticked duplicates will be skipped")
        retire, skipped = plan_apply(parse_ticked(text), current)
        keep, _ = plan_apply(parse_unticked(text), current)
        for k in skipped:
            print(f"  skip {k}: no longer a candidate (applied, retired or changed since)")
        for c in retire:
            dup = f" of {c['duplicate_of']}" if c["signal"] == "duplicate" else ""
            print(f"  retire {c['_key']} ({c['signal']}{dup})")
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
            done = set(db.aql.execute(RETIRE_AQL, bind_vars={
                "cands": [{"k": c["_key"], "sig": c["signal"], "by": c.get("duplicate_of")}
                          for c in retire],
                "batch": batch, "now": stamp}))
            print(f"retired {len(done)} memory(ies) as batch {batch}")
            dups = [c for c in retire if c["signal"] == "duplicate" and c["_key"] in done]
            if dups and not db.has_collection(SUP):
                print(f"  no {SUP} collection (migrate.py creates it): "
                      "superseded_by is set, the edges are not")
            elif dups:
                pats = db.collection("shared_patterns")
                edges = [supersede_edge(c["duplicate_of"], c["_key"], c["sim"],
                                        pats.get(c["duplicate_of"])) for c in dups]
                made = list(db.aql.execute(EDGE_AQL, bind_vars={"edges": edges,
                                                               "batch": batch}))
                print(f"added {len(made)} supersede edge(s)")
        if keep:
            kept = list(db.aql.execute(KEEP_AQL, bind_vars={
                "keys": [c["_key"] for c in keep], "now": stamp}))
            print(f"kept {len(kept)} memory(ies)")
        return 0

    mems, cands, note = load(db, now, thresholds, sim)
    queues = scan_capture_queues(os.path.expanduser(_arg("--code-root", "~/code")), now)
    out_dir = os.path.expanduser(_arg("--report-dir", "~/.arango-shared-memory/curation"))
    os.makedirs(out_dir, exist_ok=True)
    path = report_path(out_dir, now)
    text = render_report(cands, queues, too_young(mems, now, thresholds["min_age"]),
                         len(mems), now, path, thresholds, note)
    with open(path, "w") as f:
        f.write(text + "\n")
    counts = {s: sum(1 for c in cands if c["signal"] == s) for s in SIGNAL_ORDER}
    print(f"curation report: {path}")
    print("  candidates: " + ", ".join(f"{s} {n}" for s, n in counts.items())
          + (f" (duplicate check {note})" if note else "")
          + f"; capture queues waiting: {sum(q['files'] for q in queues)} file(s) "
            f"in {len(queues)} checkout(s)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
