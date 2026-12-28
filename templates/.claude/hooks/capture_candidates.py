#!/usr/bin/env python3
"""Stop hook — mine the session transcript for capture-worthy memories.

Capture is the weakest link of the shared-memory loop: recall is automatic
(SessionStart digest) but saving still depends on someone remembering
/pattern-save. This hook closes half that gap: at session end it scans the
transcript for two cheap, high-signal moments and queues them as CANDIDATES —

  - corrected calls: a Bash command or MCP call that failed, and the changed
    version of the same call that worked soon after (see "Corrected calls" below);
  - user corrections: user messages that read like a correction or redirection
    (candidate `feedback` memories — the guidance should outlive this session).

Candidates are NOT saved to shared memory (a dumb hook must not write junk into
a curated corpus). They are queued to .pattern-capture-queue/<session>.json at the
root of the session's project (hook_paths.capture_queue_dir), wherever the shell is;
the next session's digest surfaces the queue and /pattern-save reviews it with
actual judgment — save the real lessons, delete the noise.

Contract: never blocks, never prints, exits 0 on ANY failure (fail-open, like
every hook in this family). Idempotent per session: re-running overwrites this
session's queue file (and removes it if the session yields no candidates).

Triage sticks. The hook runs at every stop and re-reads the whole transcript, so
without a memory of what it already queued, deleting a reviewed queue file only
lasted until the next stop, which wrote the same candidates back. A per-session
ledger (`.seen-<session>`, a dotfile with no .json suffix so the digest does not
count it) records every candidate ever queued. One that was queued before and is
no longer in the queue file was triaged, and is not queued again. A corrected call
is remembered by its tool and error, across every session in the project, so the
same mistake made next week is not a second candidate.
"""

from __future__ import annotations

import difflib
import glob
import hashlib
import json
import os
import re
import shlex
import sys
import time

# The sibling lives beside this file; add its directory for importers that load it by path.
sys.path.insert(0, os.path.dirname(os.path.realpath(__file__)))
from capture_git import mine_repo  # noqa: E402
from hook_paths import capture_queue_dir, ensure_private_dir, working_tree_root  # noqa: E402
from secret_scrub import scrub  # noqa: E402

MIN_TOOL_CALLS = 5      # skip trivial sessions
MAX_CANDIDATES = 8
SNIPPET = 280           # max chars of evidence kept per candidate

# Correction-ish openers / phrases in a real user message. Deliberately tight:
# false negatives are fine (humans still save via /pattern-save); false
# positives waste reviewer attention.
#: User-role text the HARNESS produced, which must never be mined as something the
#: user said. Claude Code delivers several kinds of machine-generated content in a
#: user-role message, and one of them is hook feedback -- including this project's own
#: Stop gate. Triage of an r2g queue on 2026-11-13 found the only `user-correction`
#: among 22 candidates was the apply gate's own block message, matched on "still
#: failing" from the text describing a failed pattern application. The miner mined its
#: own gate as a lesson from the user.
HARNESS_PREFIXES = (
    "<system-reminder", "<local-command", "<command-name", "[SYSTEM",
    "Stop hook feedback:",       # the case above
    "PreToolUse:", "PostToolUse:", "UserPromptSubmit:",  # the other hook channels
    "Caveat: The messages below",                        # resumed-session preamble
    "This session is being continued from",              # compaction preamble
)

#: Records whose promptSource says the harness generated them. Used ONLY to exclude:
#: an unrecognised or absent value must never cause a genuine correction to be dropped,
#: because the field is not guaranteed across Claude Code versions and a silent stop to
#: all correction capture would be worse than the false positive this guards.
GENERATED_PROMPT_SOURCES = ("system",)


def _is_harness_text(entry, text):
    """True when this user-role text came from the harness rather than the person.

    Two independent signals, both exclusionary. The prefix list is the baseline and
    works on any transcript version. promptSource/isMeta are structural and catch
    kinds the list does not name yet.
    """
    if not text or text.startswith(HARNESS_PREFIXES):
        return True
    if entry.get("isMeta"):
        return True
    return entry.get("promptSource") in GENERATED_PROMPT_SOURCES


CORRECTION_RE = re.compile(
    r"(?:^\s*no\b(?!\s+(?:worries|need|problem|rush)\b)|^\s*nope\b|^\s*wrong\b|\bthat'?s\s+(?:wrong|not\s+right|not\s+what)\b"
    r"|\byou\s+should\s+have\b|\bi\s+meant\b|\binstead\s+of\s+that\b|\bdon'?t\s+do\s+that\b"
    r"|\bstop\s+doing\b|\bthat\s+broke\b|\bstill\s+(?:broken|failing|wrong)\b"
    r"|\bvery\s+weak\b|\bnot\s+acceptable\b)",
    re.IGNORECASE)

#: Text the user pasted or quoted. It is somebody else's wording, so "still wrong" in
#: it is not the user correcting anything.
QUOTED_RE = re.compile(r"<pasted_content\b.*?(?:</pasted_content[^>]*>|\Z)|\"[^\"\n]*\"|“[^”\n]*”",
                       re.DOTALL)

#: HTTP statuses that say a call was refused or the server broke.
_STATUS = r"(?:401|403|500)"

#: Text that marks a tool result as a failure when the harness did not flag it
#: (a failing command piped into `tail` exits 0, and an MCP tool returns its error
#: as an ordinary result). Every alternative is the SHAPE of a diagnostic, never a
#: bare word or number, because most tool output is data and prose that only
#: mentions them. Before 2026-12-25 the pattern matched `401`, `403`, `500`,
#: `failed`, `error` and `Exception` anywhere. In one queue triaged that day, 3 of
#: 8 candidates were such hits (a row count with 403 among its digits, a document
#: key holding the time 174500, the phrase "non-error results" in a requirements
#: file). Across 60 local transcripts it called a fifth of the results the harness
#: had not flagged failures, on text such as an `applied_failed: 0` counter,
#: `0 failed`, a line number, or `except Exception` in source being read. A missed
#: failure costs one candidate. A false one costs the reviewer's attention at every
#: triage, so an alternative that cannot tell the two apart is left out.
ERROR_MARKER_RE = re.compile("|".join((
    r"Traceback \(most recent call last\)",
    r"command not found",
    r"No such file or directory",
    r"ERR \d{3,4}",                                    # ArangoDB: [HTTP 400][ERR 1501]
    r"\bfatal:",
    r"\"error\"\s*:\s*\"",                             # MCP error envelope
    r"✗",
    # error: as a diagnostic prefix. Not opening a string literal or filling a
    # format placeholder ("error: {err}"), which is source being read, and not a
    # Rust path (Error::Parse).
    r"(?<![\"'`])\berror:(?!:)(?!\s*\{[\w.!:]*\})",
    r"^\s*(?-i:Error|ERROR)\b(?!::)",                  # ERROR tests/x.py - ImportError
    r"\berror\s*\[[A-Z]\d+\]",                         # rustc: error[E0308]
    r"\berror [A-Z]{1,4}\d{3,}\b",                     # tsc, csc, msvc: error TS2304
    r"(?<![\d.])[1-9]\d* errors?\b",                   # pytest, ruff, mypy: 2 errors
    # FAILED in capitals is a test runner's verdict; in lower case it is a counter
    # name or prose unless a count of at least one comes before it.
    r"(?-i:\bFAILED\b)",
    r"(?<![\d.])[1-9]\d* failed\b",                    # pytest: 3 failed, 9 passed
    r"\.{3,}Failed\b",                                 # pre-commit: hook........Failed
    # A raised exception, not `except Exception:` in source.
    r"(?-i:(?<!except )(?<![\w.])[\w.]*(?:Exception|EXCEPTION):)",
    r"\bException in thread\b",
    # A status code only where something says it is one.
    r"\bHTTP(?:/\d(?:\.\d)?)?[ :]\s*" + _STATUS + r"\b",
    r"(?<!\()\bstatus(?:[ _-]?code)?[\"']?\s*[:=]?\s*[\"']?" + _STATUS + r"\b",
    r"\b(?:error[ _-]?)?code[\"']?\s*[:=]\s*[\"']?" + _STATUS + r"\b",
    _STATUS + r"\s+(?:Unauthorized|Forbidden|Internal Server Error|(?:Client|Server) Error)\b",
)), re.IGNORECASE | re.MULTILINE)


def _text_of(content):
    """Flatten a tool_result / message content field to text (defensively)."""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for block in content:
            if isinstance(block, dict) and isinstance(block.get("text"), str):
                parts.append(block["text"])
        return "\n".join(parts)
    return ""


def _clean(text, limit=SNIPPET):
    """Redact secrets before truncating, so a token cut in half is not queued."""
    try:
        text = scrub(text)
    except Exception:  # noqa: BLE001 — a scrub failure must not queue the raw text
        return "[REDACTED:scrub-error]"
    return re.sub(r"\s+", " ", text or "").strip()[:limit]


# --- Corrected calls ---------------------------------------------------------
#
# Until 2026-12-25 any failure followed by any later success of "the same program" was
# a candidate, where the program was the first word of the last pipeline segment. Over
# 68 local transcripts that queued 1,070 candidates, led by `head`, `tail`, `git` and
# `sed`: a failing test run and an unrelated later command that also ended in `tail`.
#
# A reusable gotcha looks different: the CALL was wrong, and changing it fixed it. So a
# candidate now needs all of these, and a doubt on any of them drops it:
#   - a diagnostic line, which is queued as evidence (without it nobody can judge the pair);
#   - that line pointing at the program being paired, not at another part of the command;
#   - the same program and subcommand succeeding within WINDOW calls, mostly unchanged
#     but not identical (an identical retry means the code or the network changed).

WINDOW = 8              # calls to look ahead for the corrected version
MIN_SIMILARITY = 0.6

#: Programs whose failures are not gotchas: shell plumbing and file readers (a nonzero
#: exit is often a normal answer), interpreters running ad hoc code, and checkers, whose
#: red-then-green is the code under development being fixed.
ROUTINE_PROGRAMS = frozenset("""
    [ [[ . : awk basename break cat cd chmod cmp command continue cp cut date diff dirname
    do done du echo egrep elif else env esac eval exec exit export false fgrep fi file find
    for function grep head if jq kill ln local ls md5 mkdir mv paste pgrep pkill popd
    printf ps pushd pwd read return rev rg rm rmdir sed seq set shasum sleep sort source
    stat tail tee test then time touch tr trap true type uniq unset until wait wc which
    while xargs bash sh zsh python node perl ruby
    black cargo eslint flake8 jest make mypy nox playwright pre-commit pylint pyright
    pytest ruff tox tsc unittest vitest
    """.split())
#: Prefixes that run another program, which is the one that matters.
_WRAPPERS = {"sudo": 1, "time": 1, "env": 1, "do": 1, "then": 1, "else": 1, "if": 1,
             "while": 1, "until": 1, "!": 1, "{": 1, "npx": 1}
_RUN_WRAPPERS = ("uv", "poetry", "pdm", "pipenv", "hatch", "npm", "pnpm", "yarn")
#: Options that change what is printed, not what is done.
_VERBOSITY = frozenset(("-q", "-qq", "--quiet", "-v", "-vv", "--verbose", "-s", "--silent",
                        "--no-progress"))
_HEREDOC_RE = re.compile(r"<<-?\s*(['\"]?)(\w+)\1([^\n]*)\n.*?(?:\n\s*\2(?=\n|$)|\Z)", re.DOTALL)

#: Failures the call's author could not have fixed by changing the call, or that say how
#: to fix it in so many words: outages and timeouts, a harness refusal, a memory-server
#: gate working as designed, a token without the scope, and an argument-schema error
#: ("query_text: Field required").
_NOT_A_GOTCHA_RE = re.compile(
    r"tool_use_error|doesn't want to proceed|Permission for this|denied by the"
    r"|runtime_limit_exceeded|exceeds maximum allowed tokens|\btimed? ?out\b"
    r"|connection (?:refused|reset|aborted)|could not resolve host|temporarily unavailable"
    r"|rate.?limit|confirmation_(?:required|not_configured)|consolidation_required"
    r"|needs the \S+ scope|\d+ validation errors? for ", re.IGNORECASE)
#: The named file, ref or id is not there: the next call simply looked elsewhere.
_WRONG_TARGET_RE = re.compile(
    r"no such file|does not exist|couldn't find remote ref|unknown revision"
    r"|bad revision|(?:invalid|not a valid) object name|no matching distribution"
    r"|failed to push some refs|could not resolve to a", re.IGNORECASE)
#: The first words of a line in which a program reports its own error.
_REPORT_RE = re.compile(
    r"(?:error|fatal|usage|unknown|invalid|unrecognized|illegal|argument|http \d{3}"
    r"|graphql|npm err)\b[^/]", re.IGNORECASE)
_SPEAKER_RE = re.compile(r"(?:\S*/)?([\w.-]+|\(eval\))(?: [\w-]+)?:(?:\d+:)? ")


def _segments(command):
    """The simple commands inside a shell line, each a list of words.

    Heredoc bodies, redirections, leading assignments and wrappers are dropped, and the
    program is reduced to its basename. An unparseable line yields nothing.
    """
    command = _HEREDOC_RE.sub(lambda m: " " + m.group(3) + "\n", command or "")
    lexer = shlex.shlex(command.replace("\\\n", " ").replace("\n", " ; "),
                        posix=True, punctuation_chars=True)
    lexer.whitespace_split = True
    lexer.commenters = ""
    try:
        words = list(lexer)
    except ValueError:
        return []
    segments, current = [], []
    skip = False
    for word in words + [";"]:
        if skip:
            skip = False
        elif word and set(word) <= set("<>&") and set(word) & set("<>"):
            if current and current[-1].isdigit():   # the 2 of `2>&1`
                current.pop()
            skip = True
        elif word and set(word) <= set("();|&"):
            segments.append(current)
            current = []
        else:
            current.append(word)
    out = []
    for words in segments:
        while words:
            if re.match(r"\w+=", words[0]):
                words = words[1:]
            elif words[0] in _WRAPPERS and len(words) > 1:
                words = words[1:]
            elif words[0] in _RUN_WRAPPERS and words[1:2] == ["run"] and len(words) > 2:
                words = words[2:]
            else:
                break
        if words:
            words = [os.path.basename(words[0])] + words[1:]
            if re.match(r"python[\d.]*$", words[0]) and words[1:2] == ["-m"] and len(words) > 2:
                words = words[2:]
            out.append(words)
    return out


def _gotcha_segments(command):
    return [w for w in _segments(command)
            if re.match(r"[A-Za-z][\w.-]*$", w[0])
            and re.sub(r"[\d.]+$", "", w[0]) not in ROUTINE_PROGRAMS]


def _subcommand(words):
    return next((w for w in words[1:] if re.match(r"[a-z][a-z-]*$", w)), None)


def _diagnostics(out):
    """Lines in which some program reports an error, skipping ones that teach nothing."""
    lines = []
    for line in out[:4000].splitlines():
        line = line.strip()
        if (line and len(line) <= 300 and not _NOT_A_GOTCHA_RE.search(line)
                and not _WRONG_TARGET_RE.search(line)
                and (_REPORT_RE.match(line) or _SPEAKER_RE.match(line))):
            lines.append(line)
    return lines


def _mentions(line, word):
    return re.search(rf"(?<![\w/-]){re.escape(word)}(?![\w/-])", line) is not None


def _options(words):
    return {w.split("=")[0] for w in words if w.startswith("-")}


def _blaming_line(lines, words, fixed):
    """The diagnostic that points at `words`, or None when no line clearly does."""
    program, sub = words[0], _subcommand(words)
    removed = [w.split("=")[0] if w.startswith("-") else w for w in words[1:] if w not in fixed]
    # An argument both versions share says which segment failed, but the correction is
    # only visible if the options changed (`git branch -d x` -> `git branch -D x`).
    kept = ([w for w in words[1:] if w in fixed and len(w) > 4 and w != sub]
            if _options(words) != _options(fixed) else [])
    for line in lines:
        speaker = _SPEAKER_RE.match(line)
        speaker = speaker.group(1).lower() if speaker else ""
        if speaker == program.lower():
            return line
        if speaker and not _REPORT_RE.match(line):
            continue                                  # another program is speaking
        if any(len(w) > 1 and _mentions(line, w) for w in removed + kept):
            return line
        if sub and re.search(rf"\b(?:cannot|can't|unable to|failed to) {re.escape(sub)}\b", line):
            return line
    return None


def _only_verbosity(old, new, error):
    """True when nothing but -q/-v changed, unless that option is what was rejected."""
    changed = [w for w in old + new if (w in old) != (w in new)]
    return all(w in _VERBOSITY and not _mentions(error, w) for w in changed)


def _similarity(a, b):
    return difflib.SequenceMatcher(None, a, b, autojunk=False).ratio()


def _corrected_command(failed, later):
    """(error, failed segment, corrected segment) when `later` fixes `failed`, else None."""
    lines = _diagnostics(failed["out"])
    if not lines:
        return None
    before = _gotcha_segments(failed["command"])
    after = _gotcha_segments(later["command"])
    best = None
    for old in before:
        if old in after:
            continue
        for new in after:
            if new[0] != old[0] or new in before or _subcommand(new) != _subcommand(old):
                continue
            score = _similarity(old, new)
            if score < MIN_SIMILARITY or (best and score <= best[0]):
                continue
            error = _blaming_line(lines, old, new)
            if error and not _only_verbosity(old, new, error):
                best = (score, error, " ".join(old), " ".join(new))
    return best[1:] if best else None


def _flat(value, prefix=""):
    """{"a": {"b": 1}} -> {"a.b": "1"}, so two inputs can be compared field by field."""
    if isinstance(value, dict):
        out = {}
        for key, inner in value.items():
            out.update(_flat(inner, f"{prefix}.{key}" if prefix else str(key)))
        return out
    return {prefix: value if isinstance(value, str) else json.dumps(value, sort_keys=True)}


def _corrected_input(failed, later):
    """The same for an MCP call, keeping only the arguments that changed."""
    head = failed["out"][:1000]
    if _NOT_A_GOTCHA_RE.search(head):
        return None
    old, new = _flat(failed["input"]), _flat(later["input"])
    words = [re.findall(r"\w+|[^\w\s]", json.dumps(e["input"], sort_keys=True))[:800]
             for e in (failed, later)]
    if old == new or _similarity(*words) < MIN_SIMILARITY:
        return None
    message = re.search(r'"message"\s*:\s*"((?:[^"\\]|\\.)*)', head)
    if message and re.search(r"(?:^|: )None$", message.group(1)):
        return None                                   # "AQL Error: None" explains nothing
    return (message.group(1) if message else head,
            json.dumps({k: v for k, v in old.items() if new.get(k) != v}, ensure_ascii=False),
            json.dumps({k: v for k, v in new.items() if old.get(k) != v}, ensure_ascii=False))


def _corrected_calls(events):
    """One candidate per distinct (tool, error) whose call was corrected."""
    candidates, seen = [], set()
    for i, event in enumerate(events):
        if event["ok"]:
            continue
        compare = _corrected_command if event["name"] == "Bash" else _corrected_input
        for later in events[i + 1:i + 1 + WINDOW]:
            if later["name"] != event["name"] or not later["ok"]:
                continue
            found = compare(event, later)
            if not found:
                continue
            error, old, new = found
            # The tool is a program name in the normal case. Scrub it anyway: a
            # command whose first token is itself a token must not land in the
            # summary, which is not passed through _clean.
            tool = _clean(old.split()[0], 80) if event["name"] == "Bash" else event["name"]
            candidate = {
                "kind": "resolved-failure",
                "summary": f"'{tool}' failed, and a changed call worked — "
                           "is the change a reusable gotcha?",
                "evidence": {"tool": tool, "error": _clean(error),
                             "failed": _clean(old), "succeeded": _clean(new)}}
            if fingerprint(candidate) not in seen:
                seen.add(fingerprint(candidate))
                candidates.append(candidate)
            break
    return candidates


#: The verdict an MCP tool puts on its own result, ahead of the data it returns.
_ENVELOPE_RE = re.compile(r'\s*\{(?:"contractVersion":"[^"]*",)?\s*"status"\s*:\s*"(success|error)"')


def _failed(block, out):
    """Did this tool result report a failure?"""
    if block.get("is_error"):
        return True
    envelope = _ENVELOPE_RE.match(out)
    if envelope:           # a returned document may quote an error; the call still worked
        return envelope.group(1) == "error"
    return ERROR_MARKER_RE.search(out[:2000]) is not None


def mine(transcript_path):
    """Return (candidates, tool_call_count) mined from a Claude Code JSONL transcript."""
    candidates, tool_calls = _mine_all(transcript_path)
    return candidates[:MAX_CANDIDATES], tool_calls


def _mine_all(transcript_path):
    """Every candidate in the transcript, uncapped, so triaged ones can be dropped
    before the cap rather than crowding out the ones nobody has seen."""
    tool_use = {}          # id -> (name, input)
    tool_events = []       # ordered: {"name","command","input","out","ok"}, Bash + MCP
    corrections = []

    with open(transcript_path, encoding="utf-8") as fh:
        for line in fh:
            try:
                entry = json.loads(line)
            except Exception:  # noqa: BLE001
                continue
            msg = entry.get("message") or {}
            content = msg.get("content")
            etype = entry.get("type")

            if etype == "assistant" and isinstance(content, list):
                for block in content:
                    if isinstance(block, dict) and block.get("type") == "tool_use":
                        tool_use[block.get("id")] = (
                            block.get("name") or "", block.get("input") or {})

            elif etype == "user":
                if isinstance(content, list):
                    plain = []
                    for block in content:
                        if not isinstance(block, dict):
                            continue
                        if block.get("type") == "tool_result":
                            name, given = tool_use.get(block.get("tool_use_id"), ("", {}))
                            # Bash and MCP tools (hyphenated names). Edit/Write/Read churn
                            # is skipped: a fail then success there is rarely a gotcha.
                            if name != "Bash" and "-" not in name:
                                continue
                            out = _text_of(block.get("content"))
                            tool_events.append({
                                "name": name, "input": given, "ok": not _failed(block, out),
                                "command": str(given.get("command", "")), "out": out[:4000]})
                        elif block.get("type") == "text":
                            plain.append(block.get("text") or "")
                    text = "\n".join(plain)
                elif isinstance(content, str):
                    text = content
                else:
                    text = ""
                # skip harness/meta pseudo-messages; keep genuine typed input
                if not _is_harness_text(entry, text):
                    if CORRECTION_RE.search(QUOTED_RE.sub(" ", text)[:400]):
                        corrections.append(_clean(text))

    candidates = _corrected_calls(tool_events)
    for c in corrections[:4]:
        candidates.append({"kind": "user-correction",
                           "summary": "user correction/redirection — candidate feedback memory",
                           "evidence": {"message": c}})

    return candidates, len(tool_events)


def fingerprint(candidate):
    """A stable identity for a candidate.

    A corrected call is identified by its tool and error with the names and numbers
    blanked, so one mistake repeated with other arguments is one lesson.
    """
    evidence = candidate.get("evidence") or {}
    if evidence.get("tool") and evidence.get("error"):
        shape = re.sub(r"'[^']*'|\"[^\"]*\"|`[^`]*`|\S*/\S*|\b[0-9a-f]{7,}\b|\d+", "#",
                       evidence["error"])
        candidate = [evidence["tool"], shape]
    blob = json.dumps(candidate, sort_keys=True, ensure_ascii=True)
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()[:16]


def _read_json(path, default):
    try:
        with open(path, encoding="utf-8") as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return default


def triaged(queue_file, ledger_file):
    """Fingerprints queued in an earlier run that are no longer in the queue file.

    The documented triage is deleting the file (or removing entries from it), so
    anything the ledger remembers queuing that the file no longer holds was
    reviewed. A queue file that exists but cannot be read keeps everything pending
    rather than guessing.
    """
    seen = set(_read_json(ledger_file, {}).get("queued", []))
    if not os.path.exists(queue_file):
        return seen
    queued = _read_json(queue_file, None)
    if not isinstance(queued, dict):
        return set()
    still = {fingerprint(c) for c in queued.get("candidates", []) if isinstance(c, dict)}
    return seen - still


def queued_elsewhere(ledger_file):
    """Fingerprints any OTHER session in this project has already queued."""
    seen = set()
    queue = os.path.dirname(ledger_file)
    for path in glob.glob(os.path.join(glob.escape(queue), ".seen-*")):
        if os.path.basename(path) != os.path.basename(ledger_file):
            seen.update(_read_json(path, {}).get("queued", []))
    return seen


def _queue_transcript(payload):
    transcript = payload.get("transcript_path") or ""
    if not transcript or not os.path.isfile(transcript):
        return
    session = payload.get("session_id") or os.path.splitext(os.path.basename(transcript))[0]
    session = re.sub(r"[^A-Za-z0-9_-]", "-", str(session))[:80]
    queue = capture_queue_dir()
    queue_file = os.path.join(queue, f"{session}.json")
    ledger_file = os.path.join(queue, f".seen-{session}")

    candidates, tool_calls = _mine_all(transcript)
    done = triaged(queue_file, ledger_file) | queued_elsewhere(ledger_file)
    candidates = [c for c in candidates if fingerprint(c) not in done][:MAX_CANDIDATES]

    if not candidates or tool_calls < MIN_TOOL_CALLS:
        # idempotency: a re-run that finds nothing clears this session's stale file
        try:
            os.remove(queue_file)
        except OSError:
            pass
        return

    ensure_private_dir(queue)
    with open(queue_file, "w", encoding="utf-8") as fh:
        json.dump({"session_id": session,
                   "generated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                   "note": "Candidate memories mined from the session transcript. "
                           "Review with /pattern-save: save the real lessons "
                           "(pattern/feedback), then delete this file.",
                   "candidates": candidates}, fh, indent=2)
    queued = set(_read_json(ledger_file, {}).get("queued", []))
    queued.update(fingerprint(c) for c in candidates)
    with open(ledger_file, "w", encoding="utf-8") as fh:
        json.dump({"session_id": session, "queued": sorted(queued)}, fh)


def main() -> int:
    try:
        payload = json.load(sys.stdin)
    except Exception:  # noqa: BLE001
        return 0
    try:
        _queue_transcript(payload)
    except Exception:  # noqa: BLE001 — the git queue still runs
        pass
    try:
        # Commits belong to the working tree the cwd is in, not to the session. From a
        # subdirectory a second stamp would read as a first run, which queues nothing.
        mine_repo(working_tree_root())
    except Exception:  # noqa: BLE001 — fail open, and never block the transcript queue
        pass
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except SystemExit:
        raise
    except Exception:  # noqa: BLE001 — fail open: never block or break a stop
        raise SystemExit(0)
