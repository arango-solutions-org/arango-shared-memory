---
name: pattern-search
description: "Search the shared, cross-project ArangoDB memory for solutions, guidance and gotchas that other projects have already verified. Use before solving any non-trivial problem from scratch; filter memory_type=feedback for guidance on how to work, pattern for solutions."
---

# Pattern Search Skill

## Invocation
`/pattern-search <problem description>` — retrieve relevant solutions from shared memory BEFORE solving a problem.

## Purpose
Query `shared_patterns` for solutions other projects have already verified.
Run this before attempting any non-trivial problem from scratch.

Retrieval is **server-side hybrid**: the `pattern-search` MCP tool embeds your query, fuses semantic
(vector) + keyword (BM25) rankings via RRF, and re-ranks by graded salience (importance + recency +
usage). You pass text and get ranked results — no embeddings or AQL in the agent.

---

## Protocol

### Phase 1 — Search
Call the server-side tool with the raw problem description. Pass `project_id` (from
AGENTS.md/CLAUDE.md) so the read is logged for per-project analytics. Choose
`memory_type` deliberately: `feedback` for standing corrections/preferences,
`pattern` for reusable technical solutions, `project` for project facts, and omit
it only when a cross-type result set is useful:
```
Use tool: pattern-search
query_text: "<the full problem description>"
project_id: "<PROJECT_ID from AGENTS.md>"
memory_type: "feedback|pattern|project|user|reference"
limit: 8
```
Returns `{ mode: "hybrid+graph"|"hybrid"|"bm25", count, patterns: [ { _key, project_id, project_type,
problem_category, problem_description, solution_summary, tags, score, relevance, importance,
usage_count, ... } ] }`, already ranked. `mode:"bm25"` means the vector index/embeddings aren't
available yet (keyword-only) — still useful.

If the `pattern-search` tool is unavailable, fall back to the appendix query.

**Time travel (bi-temporal reads):** pass `as_of: "<ISO timestamp>"` to see the memories that were
VALID at that moment — including ones since superseded ("what did we know then?"). Use it when
auditing a past decision or comparing today's guidance with what a session would have retrieved
last month. `as_of` reads are analytical: they are not logged to the reuse funnel.

### Phase 2 — Present results
Show up to 5, highest `score` first:
```
[PATTERN-SEARCH] Found N patterns for: "<query>"  (mode: hybrid)

━━━ Pattern 1 (score 2.70 | other | project: arango-shared-memory | used 0× | 2026-07-05) ━━━
Problem: <problem_description>
Solution: <solution_summary>
Tags: <tags>   Source: <source_file>

━━━ Pattern 2 ...
```
If 0 results: `[PATTERN-SEARCH] No patterns found for "<query>". Solve it, then run /pattern-save.`

### Phase 3 — Offer application
```
Apply any of these to the current problem? [1/2/.../none]
```
Summarize how to adapt the selected pattern; note framework/data-model/constraint differences —
never blindly copy.

### Phase 4 — Reinforce on use (MANDATORY when you reuse a pattern — closes the feedback loop)
If you actually **apply** one or more of the surfaced patterns to solve the problem, you MUST record
it with a single tool call (this is the APPLY side of the read-path funnel — search records what was
*surfaced*, this records what was *reused*, and it feeds ranking so useful patterns rise over time,
and the author gets credit). Skipping it is the #1 reason the surfaced→applied metric under-reports:
```
Use tool: pattern-applied
keys: ["<applied pattern _key>", "..."]
outcome: "worked"
```
Pass only the `_key`(s) you genuinely used — not every result shown. Do this as soon as you've
applied the pattern (don't defer it to session end, where it's easily forgotten). One call, no AQL.

#### Recording a FAILED application — the half that has never been used

`outcome` is **not optional in practice**. It accepts `worked` or `failed`, and an
unrecognised value is now rejected rather than silently counted as a success.

A pattern application **FAILED** if, after you adapted it:
- the checks it was meant to make pass are still failing, **or**
- you reverted it and solved the problem a different way, **or**
- it introduced a defect you then had to fix.

```
Use tool: pattern-applied
keys: ["<pattern that did not help>"]
outcome: "failed"
```

This is a **useful signal, not a confession.** A failed apply bumps `applied_failed`
*without* boosting `usage_count` or `last_used`, which is the only mechanism by which a
pattern's ranking can ever fall. A pattern that keeps getting tried and keeps not working
is exactly what the ranking needs to learn, and the author needs to know.

> **Do not reach for `dismiss_surfaced.py` instead.** Dismissal means *reviewed and never
> tried* — a different, weaker statement. Using it for something you actually tried and
> abandoned is the easy path, and it is why `applied_failed` sat at **0 across 119
> patterns and 113 applies** (measured 2026-09-28): the honest verdict had no door, so it
> went out through the dismissal one and vanished.

**The verdict can come later.** Record the apply when you apply it (attribution), and if
the work does not survive the session — reverted, replaced, or still failing — come back
and record `outcome: "failed"` for that key before the session ends. A second call appends
a second entry to the pattern's `apply_log`, so the trail stays honest.

**If you applied 2+ patterns together**, also record the co-application so relatedness learns from
real usage (maintenance folds `co_applied` into the edge `weight` that drives graph expansion).
One `execute-aql-query` call per unordered pair `(A, B)`:
```
Use tool: execute-aql-query   database_name: "memory"
bind_vars: { "a": "shared_patterns/<key A>", "b": "shared_patterns/<key B>",
             "k": "<LEFT(CONCAT(key A, '__', key B), 250)>" }
query:
LET e = FIRST(FOR e IN pattern_relates_to
  FILTER (e._from == @a AND e._to == @b) OR (e._from == @b AND e._to == @a)
  LIMIT 1 RETURN e)
LET key = e == null ? @k : e._key
UPSERT { _key: key }
INSERT { _key: key, _from: @a, _to: @b, co_applied: 1 }
UPDATE { co_applied: (OLD.co_applied == null ? 0 : OLD.co_applied) + 1 }
IN pattern_relates_to
```
Skip silently if `pattern_relates_to` doesn't exist yet (graph layer not installed).

---

## Key invariants
- A pattern is a starting point, not a guarantee. It worked in a different context.
- Always show `project_id` and `created_at` — stale patterns from very different projects may not apply.
- Superseded memories (`superseded == true`) must never be presented — a newer pattern replaced them.
  (The server demotes them to `importance: 1`; the fallback query below excludes them outright.
  If one still slips into server results, drop it before presenting.)
- Results can be any `memory_type` (`pattern`, `feedback`, `user`, `project`, `reference`) — show the
  type when it isn't `pattern`; `feedback` memories carry `why` / `how_to_apply`, present those fields.
- Only reinforce (Phase 4) patterns the user actually applies — not every result shown.
- If MCP unavailable: `[PATTERN-SEARCH] ArangoDB unavailable — proceeding without shared memory.`

## Appendix — fallback (only if the `pattern-search` tool is absent)
```
Use tool: execute-aql-query   database_name: "memory"   bind_vars: { "q": "<problem>" }
query:
FOR p IN patterns_search
  SEARCH ANALYZER(p.problem_description IN TOKENS(@q,"text_en")
    OR p.solution_summary IN TOKENS(@q,"text_en")
    OR p.tags IN TOKENS(@q,"text_en"), "text_en")
  FILTER p.superseded != true
  SORT BM25(p) DESC LIMIT 8 RETURN p
```
(If even the `patterns_search` view is absent:
`FOR p IN shared_patterns FILTER p.superseded != true AND @kw IN p.tags ...`.)
