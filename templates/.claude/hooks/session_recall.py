#!/usr/bin/env python3
"""SessionStart hook — inject a shared-memory digest into the session context.

Prints (stdout becomes session context): open drift alerts, last sync, PRD
staleness (content hash vs project_registry.prd_sha256), the project's feedback
memories, and the top-ranked relevant memories for this project/type — so recall
happens automatically instead of depending on someone remembering /pattern-search.

Self-configuring: PROJECT_ID / PROJECT_TYPE / PRD_FILE are parsed at runtime from
./AGENTS.md (the consolidated canonical agent doc) with ./CLAUDE.md as the legacy
fallback; credentials resolve env -> arangodb-memory-mcp MCP config -> defaults
(the same three-tier chain every script uses). stdlib only — no python-arango.

FAIL-OPEN BY DESIGN: any error, missing config, or slow network exits 0 silently
within the timeout; a broken hook must never break a session start.
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import ssl
import sys
import urllib.request

# The sibling lives beside this file; add its directory for importers that load it by path.
sys.path.insert(0, os.path.dirname(os.path.realpath(__file__)))
from hook_paths import agent_doc_paths, capture_queue_dir  # noqa: E402

SERVER_ID = "arangodb-memory-mcp"
TIMEOUT = 4  # seconds per HTTP call; the whole hook budget is ~10s

# REQ-030. A full digest — 10 alert ids, 5 feedback lines at the 140/160
# truncation, 5 top-ranked lines, and the long protocol sentence — is about
# 3,000 characters. 2,400 leaves a short digest intact and binds once feedback
# and the top-ranked section are both full, which is when this text starts
# competing with the user's task.
DIGEST_CHAR_CAP = 2400

PROTOCOL_FULL = (
    "  Protocol: /pattern-search before solving (filter memory_type=feedback for "
    "guidance or pattern for solutions) -> pattern-applied immediately for any "
    "result actually reused, with outcome='worked' or outcome='failed' (a "
    "pattern you tried that did not help is a real signal — record it) -> "
    "/pattern-save after -> /prd-sync before ending a "
    "session that touched implementation files."
)
PROTOCOL_SHORT = (
    "  Protocol: /pattern-search before solving -> pattern-applied with outcome "
    "worked or failed -> /pattern-save -> /prd-sync if implementation files changed."
)
FEEDBACK_HEADER = "  Feedback memories for this project (follow these):"
TOP_HEADER = "  Top relevant memories (details: /pattern-search <problem>):"


def compose_digest(header, gap_prefix, alert_ids, staleness, feedback_lines,
                   top_lines, cap=DIGEST_CHAR_CAP, gap_suffix="", total_gaps=None):
    """Render the digest, dropping the lowest-priority lines once ``cap`` binds.

    Keep order (REQ-030): the staleness line, then alert ids, then feedback,
    then top-ranked memories. The protocol sentence shortens before any of
    those are dropped. The gap line is ``gap_prefix`` (the open-gap count),
    then the alert ids, then ``gap_suffix`` (the last sync time); the prefix
    and suffix always stay. ``total_gaps`` is how many gaps are open when that
    is more than the ids passed in; ids left out for any reason are counted as
    "+N more". Returns ``(text, kept_top)`` where ``kept_top`` is how many
    top-ranked lines survived, so the recall log records what the session
    actually saw.
    """
    original_alerts = list(alert_ids)
    total = max(total_gaps or 0, len(original_alerts))

    def render(protocol, alerts, feedback, top, stale):
        lines = [header]
        gap = gap_prefix
        if alerts:
            shown = ", ".join(alerts)
            if len(alerts) < total:
                shown += f", +{total - len(alerts)} more"
            gap += " — " + shown
        lines.append(gap + gap_suffix)
        if stale:
            lines.append(stale)
        if feedback:
            lines.append(FEEDBACK_HEADER)
            lines.extend(feedback)
        if top:
            lines.append(TOP_HEADER)
            lines.extend(top)
        lines.append(protocol)
        return "\n".join(lines)

    alerts = list(original_alerts)
    feedback = list(feedback_lines)
    top = list(top_lines)
    stale = staleness
    text = render(PROTOCOL_FULL, alerts, feedback, top, stale)
    if len(text) <= cap:
        return text, len(top)
    text = render(PROTOCOL_SHORT, alerts, feedback, top, stale)
    while len(text) > cap and top:
        top.pop()
        text = render(PROTOCOL_SHORT, alerts, feedback, top, stale)
    while len(text) > cap and feedback:
        feedback.pop()
        text = render(PROTOCOL_SHORT, alerts, feedback, top, stale)
    while len(text) > cap and alerts:
        alerts.pop()
        text = render(PROTOCOL_SHORT, alerts, feedback, top, stale)
    if len(text) > cap and stale:
        text = render(PROTOCOL_SHORT, alerts, feedback, top, None)
    return text, len(top)


def parse_claude_md(path=None):
    """Extract PROJECT_ID / PROJECT_TYPE / PRD_FILE from the project's agent-doc.

    AGENTS.md (the consolidated canonical doc) is preferred; CLAUDE.md is the
    legacy fallback. Each field is taken from the first file that supplies a
    concrete (non-placeholder) value; the main checkout's copies are read after
    the cwd's, for a git worktree whose CLAUDE.md is gitignored (see
    hook_paths.agent_doc_paths). An explicit ``path`` reads only that file.
    """
    paths = [path] if path is not None else agent_doc_paths()
    # Values may be wrapped in markdown emphasis (`id`, **id**, "id") — humans
    # format these docs. Capture permissively, then strip the decoration, so a
    # backtick-quoted PROJECT_ID doesn't silently disable the whole digest.
    fields = (("project_id", r"PROJECT_ID:\s*(\S+)"),
              ("project_type", r"PROJECT_TYPE:\s*(\S+)"),
              ("prd_file", r"PRD_FILE:\s*(\S+)"))
    out = {}
    for p in paths:
        try:
            with open(p, encoding="utf-8") as fh:
                text = fh.read()
        except OSError:
            continue
        for key, pat in fields:
            if key in out:
                continue
            m = re.search(pat, text)
            if not m:
                continue
            value = m.group(1).strip("`*_\"' ")
            if value and not value.startswith("<"):
                out[key] = value
        if len(out) == len(fields):
            break
    return out


def _from_mcp_config(key):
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


def resolve(key, default=""):
    return os.environ.get(key) or _from_mcp_config(key) or default


def aql(host, db, auth, query, bind_vars=None, insecure=False):
    """One AQL cursor call via the HTTP API. Returns the result list."""
    body = json.dumps({"query": query, "bindVars": bind_vars or {}}).encode()
    req = urllib.request.Request(
        f"{host.rstrip('/')}/_db/{db}/_api/cursor", data=body,
        headers={"Authorization": "Basic " + auth, "Content-Type": "application/json"})
    ctx = ssl._create_unverified_context() if insecure else None  # noqa: SLF001
    with urllib.request.urlopen(req, timeout=TIMEOUT, context=ctx) as r:
        return json.loads(r.read()).get("result", [])


def log_recall(host, db, auth, project_id, keys, insecure=False):
    """Record automatic SessionStart reads without conflating them with MCP searches."""
    if resolve("SHARED_MEMORY_DISABLE_RECALL_LOG", "").lower() in ("1", "true", "yes", "on"):
        return
    aql(host, db, auth, """
        LET now = DATE_ISO8601(DATE_NOW())
        LET bumped = (
          FOR key IN @keys
            LET p = DOCUMENT("shared_patterns", key)
            FILTER p != null
            UPDATE p WITH {
              surfaced_count: (p.surfaced_count == null ? 0 : p.surfaced_count) + 1,
              last_surfaced: now
            } IN shared_patterns
            RETURN NEW._key
        )
        INSERT {
          query: "session-start digest",
          project_id: @pid,
          by: "session_recall",
          mode: "session_recall",
          count: LENGTH(@keys),
          top_key: FIRST(@keys),
          hit: LENGTH(@keys) > 0,
          result_keys: @keys,
          created_at: now
        } INTO search_log
        RETURN NEW._key
    """, {"pid": project_id, "keys": keys}, insecure)


def sha256_file(path):
    try:
        h = hashlib.sha256()
        with open(path, "rb") as fh:
            for chunk in iter(lambda: fh.read(65536), b""):
                h.update(chunk)
        return h.hexdigest()
    except OSError:
        return None


def capture_queue_notice():
    """Surface queued capture candidates (mined by the Stop hook from earlier
    sessions). Printed BEFORE any network call so the nudge survives an
    unreachable database — reviewing candidates needs no connectivity."""
    try:
        queue = capture_queue_dir()
        files = [f for f in os.listdir(queue) if f.endswith(".json")]
        if not files:
            return
        n = 0
        for f in files:
            try:
                with open(os.path.join(queue, f), encoding="utf-8") as fh:
                    n += len(json.load(fh).get("candidates", []))
            except Exception:  # noqa: BLE001
                n += 1  # unreadable file still deserves review
        print(f"[SHARED-MEMORY] {n} candidate memorie(s) mined from {len(files)} earlier "
              f"session(s) await review — run /pattern-save to triage "
              f"({queue}/; save the real lessons, delete the noise).")
    except OSError:
        pass


def main() -> int:
    cfg = parse_claude_md()
    pid = cfg.get("project_id")
    if not pid:
        return 0  # not a bootstrapped project (or placeholders unrendered)

    capture_queue_notice()

    host = resolve("ARANGO_HOSTS", "http://localhost:8539").split(",")[0].strip()
    db = resolve("ARANGO_DEFAULT_DB_NAME", "memory")
    user = resolve("ARANGO_ROOT_USERNAME", "root")
    pw = resolve("ARANGO_ROOT_PASSWORD", "")
    insecure = resolve("ARANGO_VERIFY_SSL", "true").lower() in ("0", "false", "no", "off")
    auth = base64.b64encode(f"{user}:{pw}".encode()).decode()

    reg = aql(host, db, auth,
              'RETURN DOCUMENT("project_registry", @pid)', {"pid": pid}, insecure)
    reg = reg[0] if reg and reg[0] else {}

    # The total and the ids listed are separate facts: counting the ids reported
    # "10" for every project with more than ten gaps.
    gaps = aql(host, db, auth, """
        LET gaps = (
          FOR d IN drift_alerts
            FILTER d.project_id == @pid AND d.status == "open"
            SORT d.detected_at
            RETURN {req: d.req_id}
        )
        RETURN {total: LENGTH(gaps), shown: SLICE(gaps, 0, 10)}""", {"pid": pid}, insecure)
    gaps = gaps[0] if gaps else {"total": 0, "shown": []}

    feedback = aql(host, db, auth, """
        FOR p IN shared_patterns
          FILTER p.project_id == @pid AND p.memory_type == "feedback"
                 AND p.superseded != true
          SORT p.importance DESC, p.created_at DESC LIMIT 5
          RETURN {"desc": p.problem_description, "how": p.how_to_apply}""",
                   {"pid": pid}, insecure)

    top = aql(host, db, auth, """
        FOR p IN shared_patterns
          FILTER p.superseded != true
                 AND (p.project_id == @pid OR p.project_type == @ptype)
          LET lu = p.last_used != null ? p.last_used : p.created_at
          LET days = lu == null ? 0 : DATE_DIFF(lu, DATE_NOW(), 'd')
          LET score = ((p.importance == null ? 5 : p.importance) / 10.0)
                      + POW(0.995, days)
                      + LOG(1 + (p.usage_count == null ? 0 : p.usage_count)) / LOG(11)
          SORT score DESC LIMIT 5
          RETURN {key: p._key, cat: p.problem_category, type: p.memory_type,
                  "desc": p.problem_description}""",
              {"pid": pid, "ptype": cfg.get("project_type", "other")}, insecure)
    staleness = None
    prd_file = cfg.get("prd_file") or reg.get("prd_path")
    if prd_file:
        current = sha256_file(prd_file)
        stored = reg.get("prd_sha256")
        if current and stored and current != stored:
            staleness = ("  ⚠ PRD changed since the last sync — requirements may have "
                         "shifted; run /prd-sync.")
        elif current and not stored:
            staleness = "  PRD baseline not recorded yet — run /prd-sync once to store it."

    feedback_lines = []
    for item in feedback:
        how = f" — apply: {item['how']}" if item.get("how") else ""
        feedback_lines.append(f"    - {(item['desc'] or '')[:140]}{how[:160]}")
    top_lines = []
    for item in top:
        tag = f"{item.get('type') or 'pattern'}/{item.get('cat') or '?'}"
        top_lines.append(
            f"    - [{tag}] {(item['desc'] or '')[:120]}  ({item['key']})")

    text, kept_top = compose_digest(
        f"[SHARED-MEMORY] Session digest for project '{pid}':",
        f"  Open drift gaps: {gaps['total']}",
        [a.get("req") or "?" for a in gaps["shown"]],
        staleness, feedback_lines, top_lines,
        gap_suffix=f"   Last /prd-sync: {reg.get('last_sync') or 'never'}",
        total_gaps=gaps["total"])
    try:
        log_recall(host, db, auth, pid,
                   [item["key"] for item in top[:kept_top] if item.get("key")],
                   insecure)
    except Exception:  # noqa: BLE001 - telemetry must not suppress the digest
        pass
    print(text)
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except SystemExit:
        raise
    except Exception as exc:  # noqa: BLE001 - fail open: never break session start
        # Fail OPEN, but never fail SILENT. Exiting quietly makes an unreachable
        # database indistinguishable from "nothing to report" — which is exactly how
        # three multi-day total outages of this digest went unnoticed, each while
        # verify.py reported ALL CHECKS PASSED. The session still proceeds normally;
        # this line is the only thing standing between a dead read path and silence.
        print(
            f"[SHARED-MEMORY] Digest unavailable ({type(exc).__name__}: {exc}). "
            "Memory recall is NOT active for this session — mention this to the user, "
            "and see scripts/verify.py for the MCP + database liveness probe."
        )
        raise SystemExit(0)
