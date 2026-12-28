#!/usr/bin/env python3
"""Phase 3 — memory lifecycle: TTL pruning, staleness report.

Hygiene passes over shared memory:

  1. SUPERSEDE — no longer here. Until 2026-12-28 this pass demoted the older of
     every near-duplicate pair (cosine >= 0.90) unattended, and maintain.py runs it
     on a schedule, so a wrong pairing hid a memory nobody had looked at. Near-
     duplicates are now PROPOSED in the curation report (scripts/curate.py, signal
     "duplicate") and retired -- superseded_by, a pattern_supersedes edge,
     importance 1 -- only when a reviewer ticks them, with a batch restore. This
     pass only ensures the edge definition the curation apply writes to.

  2. TTL — ensure a TTL index on drift_alerts.closed_at so CLOSED alerts auto-expire
     after --ttl-days (default 90). Open alerts have no closed_at and never expire.
     (Patterns are NEVER auto-deleted — reusable knowledge.)

  3. STALE REPORT — list (never delete) low-value patterns: importance<=3 AND
     usage_count==0 AND older than --stale-days (default 180), for human review.

Idempotent. Usage:
    cd ~/code/arango-solutions-mcp-server
    poetry run python ~/code/arango-shared-memory/scripts/phase3_lifecycle.py [--dry-run] \
        [--ttl-days 90] [--stale-days 180]
"""

from __future__ import annotations

import json
import os
import sys

SERVER_ID = "arangodb-memory-mcp"
GRAPH, SUP = "memory_graph", "pattern_supersedes"
DRY_RUN = "--dry-run" in sys.argv


def _arg(flag, default):
    return float(sys.argv[sys.argv.index(flag) + 1]) if flag in sys.argv else default


TTL_DAYS = int(_arg("--ttl-days", 90))
STALE_DAYS = int(_arg("--stale-days", 180))


def _from_mcp_config(key):
    for path in ["~/.cursor/mcp.json", "~/.claude.json"]:
        p = os.path.expanduser(path)
        if os.path.exists(p):
            try:
                env = json.load(open(p))["mcpServers"][SERVER_ID]["env"]
                if key in env:
                    return env[key]
            except (KeyError, json.JSONDecodeError, OSError):
                pass
    return None


def resolve(key, default=""):
    return os.environ.get(key) or _from_mcp_config(key) or default


def main() -> int:
    try:
        from arango import ArangoClient
    except ModuleNotFoundError:
        sys.stderr.write("error: python-arango missing; run via the server's Poetry env.\n")
        return 2
    db = ArangoClient(hosts=[h.strip() for h in resolve("ARANGO_HOSTS", "http://localhost:8539").split(",")]).db(
        resolve("ARANGO_DEFAULT_DB_NAME", "memory"),
        username=resolve("ARANGO_ROOT_USERNAME", "root"),
        password=resolve("ARANGO_ROOT_PASSWORD", ""))
    print(f"Phase 3 lifecycle — db='{db.name}' ttl={TTL_DAYS}d stale={STALE_DAYS}d"
          f"{'  [DRY RUN]' if DRY_RUN else ''}")

    # --- 1. SUPERSEDE: proposed by curate.py, applied only after review ---
    # Ensure the edge definition the curation apply writes to. The graph may not
    # exist yet (phase2 never ran), so this self-heals instead of crashing.
    if not db.has_graph(GRAPH):
        if DRY_RUN:
            print(f"  supersede: graph {GRAPH!r} absent — would create it")
        else:
            db.create_graph(GRAPH)
    existing_edges = ({e["edge_collection"] for e in db.graph(GRAPH).edge_definitions()}
                      if db.has_graph(GRAPH) else set())
    if SUP not in existing_edges and not DRY_RUN:
        db.graph(GRAPH).create_edge_definition(
            edge_collection=SUP, from_vertex_collections=["shared_patterns"],
            to_vertex_collections=["shared_patterns"])
    print("  supersede: near-duplicates are proposed in the curation report "
          "(curate.py) and retired only when ticked")

    # --- 2. TTL index on closed drift_alerts ---
    coll = db.collection("drift_alerts")
    has_ttl = any(ix.get("type") == "ttl" and ix.get("fields") == ["closed_at"] for ix in coll.indexes())
    secs = TTL_DAYS * 86400
    if has_ttl:
        print(f"  ttl: index on drift_alerts.closed_at already present")
    elif DRY_RUN:
        print(f"  ttl: would create TTL index on drift_alerts.closed_at ({TTL_DAYS}d)")
    else:
        coll.add_index({"type": "ttl", "fields": ["closed_at"], "expireAfter": secs,
                        "name": "ttl_closed_alerts"})
        print(f"  ttl: created TTL index on drift_alerts.closed_at (expire {TTL_DAYS}d after close)")

    # --- 3. STALE pattern report (never deletes) ---
    stale = list(db.aql.execute(
        "FOR p IN shared_patterns "
        "FILTER (p.importance == null ? 5 : p.importance) <= 3 "
        "  AND (p.usage_count == null ? 0 : p.usage_count) == 0 "
        "  AND p.superseded != true "
        "  AND DATE_DIFF(p.created_at, DATE_NOW(), 'd') > @days "
        "SORT p.created_at RETURN {k: p._key, imp: p.importance, created: p.created_at}",
        bind_vars={"days": STALE_DAYS}))
    print(f"  stale report: {len(stale)} low-value candidate(s) for review (NOT deleted)")
    for s in stale:
        print(f"      - {s['k']} (importance={s['imp']}, created={s['created']})")

    print("\nDry run complete — no changes made." if DRY_RUN else "\nDone.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
