"""Refuse or redact credential-shaped text before it is stored.

The shapes are reimplemented from the kinds of secret Memory Defense documents
(private keys, tokens, URL passwords, assigned secrets). This is not a copy of
that pattern file. PII is intentionally absent: names and emails are how
attribution works. A placeholder value (changeme, <token>, your-api-key) is
left alone so an example can be saved.

A caller that is about to write a shared memory must treat any exception from
this module as a refusal. The capture miner redacts instead, and if a scrub
raises it stores a marker rather than the original text.
"""

from __future__ import annotations

import re

# A value that names a secret rather than being one: a placeholder, a shell or
# template variable ($ARANGO_PASSWORD, ${TOKEN}), or text this module already
# redacted, so a second scrub leaves the first one's rule name in place.
_PLACEHOLDER = re.compile(
    r"(?i)^(?:changeme|password|secret|example|placeholder|redacted|todo|"
    r"xxx+|\*+|your[-_a-z0-9]*|<[^>]+>|"
    r"\$\{?[a-z_][a-z0-9_]*\}?|\[REDACTED:[a-z_\-]+\])$"
)

# (rule name, compiled pattern, group index of the secret itself or None for
# the whole match). Group 0 is the whole match.
_RULES = (
    (
        "private_key",
        re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z ]*PRIVATE KEY-----"),
        None,
    ),
    (
        "github_token",
        re.compile(r"\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{20,}\b|github_pat_[A-Za-z0-9_]{20,}"),
        None,
    ),
    ("aws_access_key", re.compile(r"\bAKIA[0-9A-Z]{16}\b"), None),
    ("slack_token", re.compile(r"\bxox[baprs]-[A-Za-z0-9-]{10,}"), None),
    ("api_key", re.compile(r"\bsk-[A-Za-z0-9_\-]{20,}\b"), None),
    ("bearer_token", re.compile(r"(?i)\b(Bearer\s+)([A-Za-z0-9._\-]{20,})"), 2),
    (
        # Any scheme, so an Arango endpoint (https://root:pw@host:8529) is
        # covered as well as database URLs. The password stops at "/" so a
        # port or path is never taken for it.
        "url_password",
        re.compile(r"(?i)\b([a-z][a-z0-9+.\-]*://[^\s:/@]+:)([^@\s/]+)(@)"),
        2,
    ),
    (
        # The key is the end of an identifier, so ARANGO_PASSWORD,
        # AWS_SECRET_ACCESS_KEY, OPENAI_API_KEY and GITHUB_TOKEN match, while
        # secret_scrub.py:93 and max_tokens do not. The optional quote after the
        # key is what lets {"password": "..."} match.
        "assigned_secret",
        re.compile(
            r"(?i)([a-z0-9_\-]*(?:password|passwd|passphrase|secret|api[_-]?key|"
            r"access[_-]?key|token)(?![a-z0-9_\-])['\"]?\s*[=:]\s*['\"]?)([^\s'\"]{8,})"
        ),
        2,
    ),
    (
        # mysql -pS3cret: the password is glued to -p (a bare -p prompts).
        # Case-sensitive, because -P is the port.
        "cli_password",
        re.compile(r"(\b(?:mysql|mysqldump|mysqladmin|mariadb)\b[^\n|;&]*?\s-p)([^\s'\"]+)"),
        2,
    ),
    (
        # curl -u admin:pass / --user=admin:pass. A user with no colon prompts.
        "cli_password",
        re.compile(
            r"(\bcurl\b[^\n|;&]*?\s(?:-u|--user)(?:\s+|=)['\"]?[^\s:'\"]+:)([^\s'\"]+)"
        ),
        2,
    ),
)


def _placeholder(value):
    return bool(_PLACEHOLDER.fullmatch(value.strip().strip("'\"")))


def findings(text):
    """Rule names that match ``text``, in list order. Empty when nothing matches."""
    if not text:
        return []
    found = []
    for name, pattern, group in _RULES:
        matched = False
        for match in pattern.finditer(text):
            secret = match.group(group) if group else match.group(0)
            if _placeholder(secret):
                continue
            matched = True
            break
        if matched and name not in found:
            found.append(name)
    return found


def scrub(text):
    """Return text with each secret span replaced by ``[REDACTED:rule]``."""
    if not text:
        return text or ""

    def apply_rule(current, name, pattern, group):
        def repl(match):
            secret = match.group(group) if group else match.group(0)
            if _placeholder(secret):
                return match.group(0)
            token = f"[REDACTED:{name}]"
            if group is None:
                return token
            # Splice by position, not by text: the same text can occur earlier
            # in the match (postgres://postgres:postgres@db).
            whole, offset = match.group(0), match.start(0)
            return whole[: match.start(group) - offset] + token + whole[match.end(group) - offset :]

        return pattern.sub(repl, current)

    out = text
    for name, pattern, group in _RULES:
        out = apply_rule(out, name, pattern, group)
    return out


def first_in_fields(fields):
    """First ``(field, rule)`` across a mapping of name to text, or None.

    Raises if a pattern fails while scanning, so a save path can refuse
    instead of storing the original text.
    """
    for field, value in fields.items():
        if value is None:
            continue
        if isinstance(value, (list, tuple)):
            value = " ".join(str(item) for item in value)
        else:
            value = str(value)
        found = findings(value)
        if found:
            return field, found[0]
    return None


def iter_findings(value, field=""):
    """Every ``(field, rule)`` in a document-shaped value.

    Skips ``embedding`` and Arango system fields. A list of plain values is
    scanned as one field, so a tag is reported as ``tags`` rather than
    ``tags[0]``. Raises if a pattern fails while scanning.
    """
    if value is None or isinstance(value, (int, float, bool)):
        return
    if isinstance(value, str):
        for rule in findings(value):
            yield field or "value", rule
        return
    if isinstance(value, dict):
        for key, item in value.items():
            if key == "embedding" or str(key).startswith("_"):
                continue
            prefix = f"{field}.{key}" if field else str(key)
            yield from iter_findings(item, prefix)
        return
    if isinstance(value, (list, tuple)):
        if all(not isinstance(item, (dict, list, tuple)) for item in value):
            text = " ".join(str(item) for item in value if item is not None)
            for rule in findings(text):
                yield field or "value", rule
            return
        for index, item in enumerate(value):
            yield from iter_findings(item, f"{field}[{index}]")


def first_in_value(value, field=""):
    """First ``(field, rule)`` from :func:`iter_findings`, or None."""
    for hit in iter_findings(value, field):
        return hit
    return None


def quote_fields(text, supporting_key, limit=240):
    """``quote`` and ``supporting_key`` for a pattern_supersedes edge.

    The quote is a short scrubbed excerpt. A scrub failure stores a marker.
    Non-text is treated as empty so a driver handle cannot land on the edge.
    """
    if not isinstance(text, str):
        text = ""
    try:
        quote = scrub(text)
    except Exception:  # noqa: BLE001 — a scrub failure must not store the raw text
        quote = "[REDACTED:scrub-error]"
    quote = re.sub(r"\s+", " ", quote).strip()[:limit]
    return {"quote": quote, "supporting_key": supporting_key}


def memory_quote(doc, supporting_key, limit=240):
    """Quote taken from a memory document, preferring the solution summary."""
    text = ""
    if isinstance(doc, dict):
        for name in ("solution_summary", "problem_description", "why", "how_to_apply"):
            value = doc.get(name)
            if isinstance(value, str) and value.strip():
                text = value
                break
    return quote_fields(text, supporting_key, limit)
