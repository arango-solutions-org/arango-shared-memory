#!/usr/bin/env python3
"""Sweep the open drift alerts' file:line citations for displacement (/prd-sync Phase 2.6).

Every edit to a source file moves every line below it, in the PRD's citations and in
the drift alerts' citations alike. PRs sweep the PRD, because the PRD is in the diff,
and skip the alerts, because nothing in the diff points at them. On one project the
alerts half was skipped by four consecutive PRs, including one made by an agent that
was editing an alert whose own text said "sweep both". Remembering does not work, so
this script makes it a step: it reads the alerts itself and reports which pointers
moved, where to, and which alerts may be re-stamped.

Two stages, so that the common case costs nothing and the rare case is exact:

1. **Has the cited file changed since the alert's stamped commit?** One
   ``git diff --quiet <commit> -- <path>`` against the working tree. Unchanged means
   the citation cannot have moved, whatever else changed in the repo.
2. **Where does the cited line map to now?** Only for changed files: a
   ``difflib.SequenceMatcher`` line map from the file at the stamped commit to the
   working tree. A line inside an unchanged block maps exactly: same number (the
   edit was elsewhere or line-neutral) or a new number (displaced, with the
   re-cite). A line inside an edited block has no mapping: the cited code itself
   changed, and a person has to look.

Why a line map rather than the term check ``check_evidence.py`` uses: a term check
passes anything within ``TERM_CONTEXT`` lines of the symbol, so an off-by-one or
off-by-three displacement verifies green (seen three times on one project). Mapping
the exact line has no window. And it needs no term, which matters here, because an
alert's evidence is prose: the identifier beside a citation is as often the
enclosing function as the cited symbol. A term is still derived where the prose
offers one, but only as an advisory hint, never as the verdict.

Citations are parsed from the alert's ``evidence`` text: ``path/to/file.py:NN``,
``:NN-MM`` ranges, and bare ``:NN`` continuations, which inherit the preceding path
(the form a hand-transcribed list most often drops).

Input:
    --from-db             fetch this project's open alerts directly (credentials and
                          PROJECT_ID resolve exactly as the SessionStart hook does)
    stdin                 otherwise: {"alerts": [{"req_id", "evidence", "commit",
                          "detected_at"}, ...]}
    --base origin/main    the default branch. A re-stamp is offered only when every
                          cited file is identical to it, and stamps ITS commit: a
                          branch commit can be squashed away and never reach main.

stdout: JSON. Per alert: ``status`` (clean | remap | needs_look), per-citation
verdicts, ``suggested_evidence`` for a remap, ``detected_at`` as stored (pass it back
with every write to the alert), and ``restamp`` ({branch, commit} or
null with ``restamp_blocked`` saying why). Exit 0 = every alert clean, 1 = at least
one remap or needs_look, 2 = malformed input, no git, or the fetch failed.

Citation verdicts: unchanged | intact | displaced | edited | unverifiable.
"""

from __future__ import annotations

import argparse
import base64
import difflib
import json
import os
import re
import subprocess
import sys

HERE = os.path.dirname(os.path.realpath(__file__))

# A path needs an extension; a bare continuation must follow whitespace or
# punctuation so that ISO times (15:30:00) and "file.py:12" itself never match it.
# One leading dot is part of the path (.github/workflows/ci.yml), but the
# dots of a relative prefix or an ellipsis are not: "../src/a.py" is src/a.py.
_CITATION = re.compile(
    r"(?P<path>(?:(?<![\w./-])\.)?[A-Za-z0-9_][\w./-]*\.[A-Za-z][A-Za-z0-9]*):(?P<start>\d+)(?:-(?P<end>\d+))?"
    r"|(?:(?<=[\s(,;])|^):(?P<bstart>\d+)(?:-(?P<bend>\d+))?")
_PAREN = re.compile(r"\s*\(([^)]*)")
_BACKTICK = re.compile(r"`([^`]+)`")
_TOKEN = re.compile(r"[A-Za-z_][\w-]*")

CLEAN_VERDICTS = {"unchanged", "intact"}


def parse_citations(evidence: str):
    """Return [(path, start, end, term_hint), ...] in order of appearance."""
    out, last_path = [], None
    for m in _CITATION.finditer(evidence or ""):
        if m.group("path"):
            path, start, end = m.group("path"), m.group("start"), m.group("end")
            last_path = path
        else:
            if last_path is None:
                continue  # a bare :NN with no path before it names nothing
            path, start, end = last_path, m.group("bstart"), m.group("bend")
        start = int(start)
        end = int(end) if end else start
        out.append((path, start, end, _term_hint(evidence[m.end():])))
    return out


def _term_hint(after: str):
    """The identifier in the parenthetical right after a citation, if it has one.

    Prefers a backticked token; otherwise the first token that looks like code
    (snake_case, kebab-case or camelCase), so prose such as "(the delete action)"
    or "(clause 3, DONE)" yields nothing rather than "the" or "DONE". A constant
    like MAX_RETRIES still qualifies through its underscore.
    """
    m = _PAREN.match(after)
    if not m:
        return None
    inner = m.group(1)
    tick = _BACKTICK.search(inner)
    if tick:
        return tick.group(1).strip()
    for tok in _TOKEN.findall(inner):
        camel = any(c.islower() for c in tok) and any(c.isupper() for c in tok[1:])
        if "_" in tok or "-" in tok.strip("-") or camel:
            return tok
    return None


class Git:
    def __init__(self, root: str):
        self.root = root
        self._blobs: dict = {}
        self._maps: dict = {}

    def run(self, *args, check=False):
        return subprocess.run(["git", "-C", self.root, *args], capture_output=True,
                              text=True, check=check)

    def resolve(self, rev):
        if not rev:
            return None
        r = self.run("rev-parse", "--verify", "-q", f"{rev}^{{commit}}")
        return r.stdout.strip() if r.returncode == 0 else None

    def changed_since(self, commit, path) -> bool:
        """Working tree vs commit, for one path. True when they differ."""
        return self.run("diff", "--quiet", commit, "--", path).returncode != 0

    def lines_at(self, commit, path):
        key = (commit, path)
        if key not in self._blobs:
            r = self.run("show", f"{commit}:{path}")
            self._blobs[key] = r.stdout.splitlines() if r.returncode == 0 else None
        return self._blobs[key]

    def line_map(self, commit, path, current):
        """Old line number -> new line number, for lines in unchanged blocks only."""
        key = (commit, path)
        if key not in self._maps:
            old = self.lines_at(commit, path)
            mapping = {}
            sm = difflib.SequenceMatcher(None, old, current, autojunk=False)
            for tag, i1, i2, j1, _j2 in sm.get_opcodes():
                if tag == "equal":
                    for k in range(i2 - i1):
                        mapping[i1 + k + 1] = j1 + k + 1
            self._maps[key] = mapping
        return self._maps[key]


def _read(root, path):
    try:
        with open(os.path.join(root, path), encoding="utf-8", errors="replace") as fh:
            return fh.read().splitlines()
    except OSError:
        return None


def _term_found(lines, start, end, term, context=3):
    if not term or lines is None:
        return None
    lo, hi = max(0, start - 1 - context), min(len(lines), end + context)
    return term.lower() in "\n".join(lines[lo:hi]).lower()


def check_citation(git: Git, commit, path, start, end, term):
    """Verdict for one citation. Returns a dict."""
    res = {"evidence": f"{path}:{start}" + (f"-{end}" if end != start else ""),
           "path": path, "term_hint": term}
    current = _read(git.root, path)
    if current is None:
        res.update(verdict="unverifiable", detail=f"{path} does not exist in the working tree")
        return res
    res["term_found"] = _term_found(current, start, end, term)
    if commit is None:
        res.update(verdict="unverifiable",
                   detail="the alert's commit stamp is missing or not in this clone, "
                          "so there is no baseline to map from")
        return res
    old = git.lines_at(commit, path)
    if old is None:
        res.update(verdict="unverifiable",
                   detail=f"{path} did not exist at the stamped commit: the stamp "
                          "does not describe this citation")
        return res
    if end > len(old):
        res.update(verdict="unverifiable",
                   detail=f"cited line is past the end of {path} at the stamped commit "
                          f"({len(old)} lines): the citation was wrong when stamped")
        return res
    if not git.changed_since(commit, path):
        res["verdict"] = "unchanged"
        return res
    mapping = git.line_map(commit, path, current)
    new_start, new_end = mapping.get(start), mapping.get(end)
    if new_start is None or new_end is None or new_end - new_start != end - start:
        res.update(verdict="edited",
                   detail="the cited line itself was changed or removed since the "
                          "stamped commit; re-find the symbol and re-check it")
        return res
    if new_start == start:
        res["verdict"] = "intact"
    else:
        res.update(verdict="displaced", new_start=new_start, new_end=new_end,
                   new_evidence=f"{path}:{new_start}" + (
                       f"-{new_end}" if new_end != new_start else ""))
        res["term_found"] = _term_found(current, new_start, new_end, term)
    return res


def _suggest(evidence: str, results):
    """Rewrite the alert's evidence text with every displaced number replaced.

    Rewritten span by span, in the alert's own wording, so a bare ":NN"
    continuation stays bare.
    """
    pieces, pos, seen_path = [], 0, False
    remaining = iter(results)
    for m in _CITATION.finditer(evidence):
        # Skip exactly what parse_citations skips, so results stay aligned.
        if m.group("path"):
            seen_path = True
        elif not seen_path:
            continue
        r = next(remaining, None)
        if r is None:
            break
        if r["verdict"] != "displaced":
            continue
        span_start = m.start("start") if m.group("path") else m.start("bstart")
        new = str(r["new_start"]) + (f"-{r['new_end']}" if r["new_end"] != r["new_start"] else "")
        pieces.append(evidence[pos:span_start])
        pieces.append(new)
        pos = m.end()
    pieces.append(evidence[pos:])
    return "".join(pieces)


def sweep_alert(git: Git, alert, base_commit, base_branch):
    evidence = alert.get("evidence") or ""
    commit = git.resolve(alert.get("commit"))
    cites = parse_citations(evidence)
    results = [check_citation(git, commit, p, s, e, t) for p, s, e, t in cites]
    out = {"req_id": alert.get("req_id"), "stamped_commit": alert.get("commit"),
           "detected_at": alert.get("detected_at"), "citations": results}
    verdicts = {r["verdict"] for r in results}
    if not results:
        out.update(status="needs_look", detail="no file:line citation found in evidence")
    elif verdicts <= CLEAN_VERDICTS:
        out["status"] = "clean"
    elif verdicts <= CLEAN_VERDICTS | {"displaced"}:
        out["status"] = "remap"
        out["suggested_evidence"] = _suggest(evidence, results)
    else:
        out["status"] = "needs_look"

    # Re-stamp only what was actually verified, and only against a commit whose
    # cited files are exactly the working tree's - otherwise the new stamp would
    # describe line numbers that commit does not have.
    out["restamp"], out["restamp_blocked"] = None, None
    if out["status"] == "needs_look":
        out["restamp_blocked"] = "citations not verified"
    else:
        paths = sorted({r["path"] for r in results})
        target = base_commit or git.resolve("HEAD")
        differs = [p for p in paths if git.changed_since(target, p)]
        if differs:
            out["restamp_blocked"] = (
                f"{', '.join(differs)} differ from {base_branch or 'HEAD'} "
                "(uncommitted or unmerged): a stamp here would describe code the "
                "stamped commit does not have")
        else:
            out["restamp"] = {"branch": base_branch or None,
                              "commit": git.run("rev-parse", "--short", target).stdout.strip()}
    return out


def fetch_alerts():
    """This project's open alerts, read the way the SessionStart hook reads them."""
    sys.path.insert(0, os.path.join(HERE, "..", "..", "hooks"))
    import session_recall as sr  # noqa: E402 - sibling install dir, resolved at runtime

    pid = sr.parse_claude_md().get("project_id")
    if not pid:
        raise RuntimeError("no PROJECT_ID in AGENTS.md/CLAUDE.md")
    host = sr.resolve("ARANGO_HOSTS", "http://localhost:8539").split(",")[0].strip()
    db = sr.resolve("ARANGO_DEFAULT_DB_NAME", "memory")
    user = sr.resolve("ARANGO_ROOT_USERNAME", "root")
    pw = sr.resolve("ARANGO_ROOT_PASSWORD", "")
    insecure = sr.resolve("ARANGO_VERIFY_SSL", "true").lower() in ("0", "false", "no", "off")
    auth = base64.b64encode(f"{user}:{pw}".encode()).decode()
    return pid, sr.aql(host, db, auth, """
        FOR a IN drift_alerts
          FILTER a.project_id == @pid AND a.status == "open"
          SORT a.req_id
          RETURN {req_id: a.req_id, evidence: a.evidence, commit: a.commit,
                  branch: a.branch, detected_at: a.detected_at}""", {"pid": pid}, insecure)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
    ap.add_argument("--from-db", action="store_true",
                    help="fetch this project's open alerts instead of reading stdin")
    ap.add_argument("--base", default="",
                    help="default-branch ref, e.g. origin/main; re-stamps use its commit")
    ap.add_argument("--root", default=".", help="checkout to sweep (default: cwd)")
    args = ap.parse_args(argv)

    git = Git(args.root)
    if git.run("rev-parse", "--git-dir").returncode != 0:
        json.dump({"error": f"{args.root} is not a git checkout"}, sys.stdout)
        print()
        return 2

    try:
        if args.from_db:
            project, alerts = fetch_alerts()
        else:
            payload = json.load(sys.stdin)
            alerts = payload["alerts"] if isinstance(payload, dict) else payload
            project = payload.get("project_id") if isinstance(payload, dict) else None
        assert isinstance(alerts, list)
    except Exception as exc:  # noqa: BLE001 - one uniform failure for any bad input
        json.dump({"error": f"could not load alerts: {exc}"}, sys.stdout)
        print()
        return 2

    base_commit = git.resolve(args.base) if args.base else None
    if args.base and base_commit is None:
        json.dump({"error": f"--base {args.base} does not resolve in this clone"}, sys.stdout)
        print()
        return 2
    base_branch = args.base.split("/", 1)[-1] if args.base else ""

    results = [sweep_alert(git, a, base_commit, base_branch) for a in alerts]
    count = {s: sum(1 for r in results if r["status"] == s)
             for s in ("clean", "remap", "needs_look")}
    json.dump({"project_id": project, "base": args.base or None, "alerts": results,
               "summary": {"alerts": len(results), **count}}, sys.stdout, indent=2)
    print()
    return 0 if count["remap"] == count["needs_look"] == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
