#!/usr/bin/env python3
"""Install/refresh shared-memory hook enforcement in bootstrapped local projects.

Projects are discovered by any canonical bootstrap marker, so unrelated repositories
under the scan root are untouched. Existing Cursor hooks are
merged by event/command; unrelated hook entries are preserved. The canonical
Claude digest/stop/apply hooks, the skills, and the estate-wide Cursor rules that
are copied verbatim are refreshed at the same time.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[1]
TEMPLATE_ROOT = REPO_ROOT / "templates" / ".cursor"
CLAUDE_TEMPLATE_ROOT = REPO_ROOT / "templates" / ".claude"
CURSOR_HOOK_FILES = (
    "shared_memory_session_start.py",
    "shared_memory_drift_queue.py",
    "shared_memory_apply_tracker.py",
    "shared_memory_stop_gate.py",
)
# dismiss_surfaced.py and reconcile_drift_queue.py must roll out with drift_stop_gate.sh:
# the gate's block message names the first, and the gate runs the second with `|| true`,
# so shipping the gate alone either points projects at a missing script or silently
# skips shell edits. drift_queue.py rolls out too, because the reconciler imports from it,
# and hook_paths.py, because every hook that reads the agent doc or writes state does.
CLAUDE_HOOK_FILES = (
    "session_recall.py",
    "drift_queue.py",
    "drift_stop_gate.sh",
    "pattern_apply_tracker.py",
    "dismiss_surfaced.py",
    "reconcile_drift_queue.py",
    "capture_candidates.py",
    "capture_git.py",
    "secret_scrub.py",
    "hook_paths.py",
)
# Skills were never synced by this tool, only placed once by bootstrap_project.sh (which
# skips existing files). The result was silent permanent drift: as of 2026-08-25, 29 of 32
# deployed copies of prd-sync/SKILL.md still had the Phase-5 drift-queue loop bug and the
# pre-AGENTS.md identity path, and one project was 140 lines behind. Unlike hooks these are
# nested paths, so they carry their subdirectory.
# Estate-wide rules copied verbatim. workflow.mdc is NOT here: bootstrap renders it
# per project, so a byte comparison would report every project as drifted.
CURSOR_RULE_FILES = (
    "fix-upstream-dont-fork.mdc",
)
CLAUDE_SKILL_FILES = (
    "prd-sync/SKILL.md",
    "prd-sync/check_evidence.py",
    "prd-sync/sweep_alerts.py",
    "pattern-save/SKILL.md",
    "pattern-search/SKILL.md",
    "arangodb-visualizer-customizer/SKILL.md",
    "arangodb-visualizer-customizer/examples.md",
)
# Projects this tool must never touch. Empty since 2026-12-25, when its one entry,
# contextual-data-fabric, moved to VERSIONED_PROJECTS below. Kept because the next
# exclusion has to survive every future --apply, not just the one it was decided on.
#
# A project can also opt out on its own by creating a `.no-shared-memory-rollout` file in
# its root — same spirit as the `.no-drift-gate` bypass. Prefer the marker for repos whose
# owners decide for themselves; use this list when the exclusion is ours to remember.
EXCLUDED_PROJECTS: tuple[str, ...] = ()
# Projects that deliver .claude/ to their team through git, so an update is a pull request
# there and not a file copy here. contextual-data-fabric adopted the hooks that way in its
# #365. Every worktree and every teammate's clone runs the copy on its own branch, so
# writing to one checkout reaches nobody else, and leaves tracked files modified under
# whoever is working in it.
#
# They are discovered and reported like any other project: exclusion is what let this one
# fall behind unseen. What differs is the write:
#   - a bulk --apply (which the post-merge hook runs unattended) reports "needs-pr" and
#     writes nothing; `--project <checkout> --apply` writes, normally to a worktree on a
#     branch meant for review;
#   - only .claude/ is managed. No ignore lines, because ignoring a file a team receives
#     through git hides the next new hook from the commit that should carry it. No
#     .pre-update backups, because git has the history. No .cursor/, which such a project
#     adopts by choice.
VERSIONED_PROJECTS = (
    "contextual-data-fabric",
)
OPT_OUT_MARKER = ".no-shared-memory-rollout"
# This tool OWNS these paths: it overwrites them from templates/ on every run. A
# project that versions them fights the tool -- 9 of 30 did. Their copies follow the
# branch, so checking out anything older than the last refresh silently reverts the
# hooks on disk, the next rollout restores them, and the working tree is dirty again.
# agentic-graph-analytics did exactly that on 2026-12-01, hours after its refresh was
# committed. Ignoring them is the same rule this estate already states to projects in
# fix-upstream-dont-fork.mdc: do not keep a copy of something you do not own.
#
# The scripts stay on disk -- bootstrap_project.sh and this tool install them. Only
# git stops carrying them, so a fresh clone gets them from the rollout, not from
# whichever revision the branch happens to sit on.
IGNORE_LINES = (
    ".cursor/.shared-memory-sessions/",
    # The hooks manifest is rewritten here whenever a template command changes, so a
    # project that versions it reverts its own hooks on any checkout older than the
    # last refresh -- the same churn the hook scripts caused. merged_hooks() keeps a
    # project's own entries, so this is a default and not a verdict: a project that
    # adds Cursor hooks of its own can drop the line and version the file again.
    ".cursor/hooks.json",
    ".cursor/hooks.json.pre-update.*",
    ".cursor/hooks/*.pre-update.*",
    ".cursor/rules/*.mdc.pre-update.*",
    ".cursor/hooks/shared_memory_*.py",
    # Named one file at a time, deliberately. Every bootstrapped project keeps its own
    # rules in this directory -- workflow.mdc is in all 30, and several carry a dozen
    # more -- so `.cursor/rules/*.mdc` would stop a project versioning its own writing.
    # Only rules this tool overwrites byte-for-byte belong here; see CURSOR_RULE_FILES,
    # which the tests hold this list against.
    # .cursor/rules/fix-upstream-dont-fork.mdc is deliberately absent, and was briefly
    # listed here in error. The tool does overwrite it, but five projects ship a tracked
    # tests/test_upstream_markers.py whose last test does RULE.read_text() with no
    # existence guard, so a clone without the file fails CI. A file this tool rewrites
    # is safe to ignore only when nothing in a clone reads it; this one is published
    # content, not infrastructure.
    # .claude/settings.json is deliberately absent. merged_claude_settings() preserves
    # everything it does not own, and all 30 projects keep a "permissions" block there.
    # That is the project's security configuration; it must stay reviewable in git.
) + tuple(f".claude/hooks/{name}" for name in CLAUDE_HOOK_FILES) + tuple(
    # Derived, not written out: a file added to either tuple cannot acquire an owner
    # here and lose its ignore line, which is how this list would otherwise go stale.
    # Named per file rather than per directory because projects keep skills of their
    # own beside ours -- aql, pr-review, code-quality-review, scorecard-refresh.
    f".claude/skills/{rel}" for rel in CLAUDE_SKILL_FILES
)
SKIP_DIRS = {".git", "node_modules", ".venv", "venv", "__pycache__", "build", "dist"}


# Any ONE of these means "this repo was bootstrapped by us" and is safe to refresh.
# Keying solely on the Claude SessionStart hook silently excluded the projects most
# likely to be stale: a repo bootstrapped before the hook existed, or one that got
# skills but never got hooks, was invisible and therefore unreachable by every
# rollout ever run. contextual-data-fabric sat that way with 8 skills, zero hooks, a
# prd-sync skill 140 lines behind, and no check_evidence.py at all.
#
# Every marker is specific to this system — no unrelated repository has a
# skills/prd-sync/SKILL.md — so widening discovery does not widen blast radius.
BOOTSTRAP_MARKERS = (
    Path(".claude") / "hooks" / "session_recall.py",
    Path(".claude") / "skills" / "prd-sync" / "SKILL.md",
    Path(".claude") / "skills" / "pattern-search" / "SKILL.md",
    Path(".cursor") / "hooks" / "shared_memory_session_start.py",
)


def is_bootstrapped(here: Path) -> bool:
    """True when any canonical marker is present (see BOOTSTRAP_MARKERS)."""
    return any((here / marker).is_file() for marker in BOOTSTRAP_MARKERS)


def is_linked_worktree(here: Path) -> bool:
    """True for a linked git worktree: its .git is a file naming .git/worktrees/<name>.

    A linked worktree runs its main checkout's hooks (templates/.claude/settings.json),
    so it never needs a rollout of its own, and refreshing one is how an excluded
    project gets touched anyway: EXCLUDED_PROJECTS matches directory names, and five
    worktrees of contextual-data-fabric named cdf-* were discovered (2026-11-06).
    A submodule's .git file names .git/modules/ and is not a worktree.
    """
    dot_git = here / ".git"
    if not dot_git.is_file():
        return False
    try:
        line = dot_git.read_text(encoding="utf-8").strip()
    except OSError:
        return False
    return line.startswith("gitdir:") and "/worktrees/" in line.replace(os.sep, "/")


def is_versioned(project: Path) -> bool:
    """True for a VERSIONED_PROJECTS checkout, including a linked worktree of one.

    A worktree's directory can have any name, so it is identified by the repository
    its .git file points into: <repo>/.git/worktrees/<name>.
    """
    name = project.name
    if is_linked_worktree(project):
        gitdir = (project / ".git").read_text(encoding="utf-8").strip()[len("gitdir:"):]
        name = Path(gitdir.strip()).parents[2].name
    return name in VERSIONED_PROJECTS


def is_template_source(here: Path) -> bool:
    """The templates/ directory of any arango-shared-memory checkout, not just this one.

    Its .claude/ is the source the rollout copies from. Run from a worktree of this
    repo, the main checkout's templates/ looked like a bootstrapped project.
    """
    return here.name == "templates" and (here.parent / "scripts" / Path(__file__).name).is_file()


def discover(root: Path) -> list[Path]:
    projects: list[Path] = []
    for current, dirs, _ in os.walk(root):
        dirs[:] = [name for name in dirs if name not in SKIP_DIRS]
        here = Path(current)
        if here == REPO_ROOT / "templates" or is_template_source(here):
            dirs[:] = []
            continue
        if is_bootstrapped(here) and is_linked_worktree(here):
            dirs[:] = []
            continue
        if is_bootstrapped(here):
            if here.name in EXCLUDED_PROJECTS or (here / OPT_OUT_MARKER).is_file():
                dirs[:] = []          # recognised, deliberately skipped
                continue
            projects.append(here)
            dirs[:] = []
    return sorted(projects)


def _load_json(path: Path) -> dict[str, Any]:
    with path.open(encoding="utf-8") as fh:
        value = json.load(fh)
    if not isinstance(value, dict):
        raise ValueError(f"{path} must contain a JSON object")
    return value


def merged_hooks(existing: dict[str, Any], template: dict[str, Any]) -> dict[str, Any]:
    merged = dict(existing)
    merged["version"] = 1
    hooks = dict(merged.get("hooks") or {})
    for event, wanted_entries in template["hooks"].items():
        entries = list(hooks.get(event) or [])
        by_command = {
            entry.get("command"): i
            for i, entry in enumerate(entries)
            if isinstance(entry, dict) and entry.get("command")
        }
        for wanted in wanted_entries:
            command = wanted["command"]
            if command in by_command:
                entries[by_command[command]] = wanted
            else:
                entries.append(wanted)
        hooks[event] = entries
    merged["hooks"] = hooks
    return merged


#: The script a canonical Claude hook command runs, in both the old cwd-relative form
#: (``python3 .claude/hooks/x.py``) and the worktree-aware one.
CLAUDE_HOOK_SCRIPT_RE = re.compile(r"\.claude/hooks/([A-Za-z0-9_]+\.(?:py|sh))")


def _hook_script(hook: Any) -> str | None:
    if not isinstance(hook, dict):
        return None
    match = CLAUDE_HOOK_SCRIPT_RE.search(str(hook.get("command") or ""))
    return match.group(1) if match else None


def _refreshed_hook_commands(hooks: dict[str, Any], template: dict[str, Any]) -> dict[str, Any]:
    """Each hook already present that runs a template script gets the template's hook.

    Only hooks a project already has are touched; nothing is added, and other hooks and
    every group's matcher are kept. Without this a changed command form never reached
    an existing project: the cwd-relative commands failed in every git worktree
    (2026-11-06), and the worktree-aware ones existed only in new bootstraps.
    """
    wanted = {}
    for event, groups in (template.get("hooks") or {}).items():
        for group in groups:
            for hook in group.get("hooks") or []:
                script = _hook_script(hook)
                if script:
                    wanted[(event, script)] = hook
    refreshed = {}
    for event, groups in hooks.items():
        if not isinstance(groups, list):
            refreshed[event] = groups
            continue
        new_groups = []
        for group in groups:
            if isinstance(group, dict) and isinstance(group.get("hooks"), list):
                group = dict(group)
                group["hooks"] = [dict(wanted.get((event, _hook_script(h)), h))
                                  if _hook_script(h) else h for h in group["hooks"]]
            new_groups.append(group)
        refreshed[event] = new_groups
    return refreshed


def merged_claude_settings(existing: dict[str, Any], template: dict[str, Any]) -> dict[str, Any]:
    """Add/refresh the apply-tracker entry and refresh the canonical hook commands a
    project already has; preserve all other user settings."""
    merged = dict(existing)
    hooks = _refreshed_hook_commands(dict(merged.get("hooks") or {}), template)
    wanted = next(
        entry
        for entry in template["hooks"]["PostToolUse"]
        if "pattern-search" in entry.get("matcher", "")
    )
    entries = list(hooks.get("PostToolUse") or [])
    index = next(
        (i for i, entry in enumerate(entries)
         if isinstance(entry, dict) and "pattern-search" in entry.get("matcher", "")),
        None,
    )
    if index is None:
        entries.append(wanted)
    else:
        entries[index] = wanted
    hooks["PostToolUse"] = entries
    merged["hooks"] = hooks
    return merged


def _backup(path: Path, stamp: str) -> None:
    shutil.copy2(path, path.with_name(f"{path.name}.pre-update.{stamp}"))


def _write_json(path: Path, value: dict[str, Any]) -> None:
    path.write_text(json.dumps(value, indent=2) + "\n", encoding="utf-8")


def _append_gitignore(project: Path) -> bool:
    path = project / ".gitignore"
    existing = path.read_text(encoding="utf-8") if path.exists() else ""
    present = set(existing.splitlines())
    missing = [line for line in IGNORE_LINES if line not in present]
    if not missing:
        return False
    prefix = "" if not existing or existing.endswith("\n") else "\n"
    with path.open("a", encoding="utf-8") as fh:
        fh.write(prefix + "\n".join(missing) + "\n")
    return True


def install(project: Path, *, apply: bool, stamp: str) -> tuple[str, list[str]]:
    changes: list[str] = []
    cursor_dir = project / ".cursor"
    hooks_dir = cursor_dir / "hooks"
    rules_dir = cursor_dir / "rules"
    hooks_json = cursor_dir / "hooks.json"
    template_json = _load_json(TEMPLATE_ROOT / "hooks.json")
    claude_dir = project / ".claude"
    claude_hooks_dir = claude_dir / "hooks"
    claude_skills_dir = claude_dir / "skills"
    claude_settings = claude_dir / "settings.json"
    claude_template_settings = _load_json(CLAUDE_TEMPLATE_ROOT / "settings.json")

    try:
        existing = _load_json(hooks_json) if hooks_json.exists() else {}
        existing_claude = _load_json(claude_settings) if claude_settings.exists() else {}
    except (json.JSONDecodeError, ValueError) as exc:
        return "error", [str(exc)]
    merged = merged_hooks(existing, template_json)
    merged_claude = merged_claude_settings(existing_claude, claude_template_settings)
    if not hooks_json.exists() or existing != merged:
        changes.append(".cursor/hooks.json")
    if not claude_settings.exists() or existing_claude != merged_claude:
        changes.append(".claude/settings.json")

    for name in CURSOR_HOOK_FILES:
        src = TEMPLATE_ROOT / "hooks" / name
        dst = hooks_dir / name
        if not dst.exists() or src.read_bytes() != dst.read_bytes():
            changes.append(f".cursor/hooks/{name}")
    for name in CURSOR_RULE_FILES:
        src = TEMPLATE_ROOT / "rules" / name
        dst = rules_dir / name
        if not dst.exists() or src.read_bytes() != dst.read_bytes():
            changes.append(f".cursor/rules/{name}")
    for name in CLAUDE_HOOK_FILES:
        src = CLAUDE_TEMPLATE_ROOT / "hooks" / name
        dst = claude_hooks_dir / name
        if not dst.exists() or src.read_bytes() != dst.read_bytes():
            changes.append(f".claude/hooks/{name}")
    for rel in CLAUDE_SKILL_FILES:
        src = CLAUDE_TEMPLATE_ROOT / "skills" / rel
        dst = claude_skills_dir / rel
        if not src.exists():
            continue
        if not dst.exists() or src.read_bytes() != dst.read_bytes():
            changes.append(f".claude/skills/{rel}")

    gitignore = project / ".gitignore"
    current_ignore = gitignore.read_text(encoding="utf-8") if gitignore.exists() else ""
    if any(line not in set(current_ignore.splitlines()) for line in IGNORE_LINES):
        changes.append(".gitignore")

    versioned = is_versioned(project)
    if versioned:
        changes = [change for change in changes if change.startswith(".claude/")]

    if not changes:
        return "unchanged", []
    if not apply:
        return "would-update", changes

    if not versioned:
        hooks_dir.mkdir(parents=True, exist_ok=True)
    claude_hooks_dir.mkdir(parents=True, exist_ok=True)
    if ".cursor/hooks.json" in changes:
        if hooks_json.exists():
            _backup(hooks_json, stamp)
        _write_json(hooks_json, merged)
    if ".claude/settings.json" in changes:
        if claude_settings.exists() and not versioned:
            _backup(claude_settings, stamp)
        _write_json(claude_settings, merged_claude)
    for name in CURSOR_HOOK_FILES:
        rel = f".cursor/hooks/{name}"
        if rel not in changes:
            continue
        src = TEMPLATE_ROOT / "hooks" / name
        dst = hooks_dir / name
        if dst.exists():
            _backup(dst, stamp)
        shutil.copy2(src, dst)
        dst.chmod(dst.stat().st_mode | stat.S_IXUSR)
    for name in CURSOR_RULE_FILES:
        if f".cursor/rules/{name}" not in changes:
            continue
        src = TEMPLATE_ROOT / "rules" / name
        dst = rules_dir / name
        dst.parent.mkdir(parents=True, exist_ok=True)
        if dst.exists():
            _backup(dst, stamp)
        shutil.copy2(src, dst)
        # no chmod +x: a rule is a document.
    for name in CLAUDE_HOOK_FILES:
        rel = f".claude/hooks/{name}"
        if rel not in changes:
            continue
        src = CLAUDE_TEMPLATE_ROOT / "hooks" / name
        dst = claude_hooks_dir / name
        if dst.exists() and not versioned:
            _backup(dst, stamp)
        shutil.copy2(src, dst)
        dst.chmod(dst.stat().st_mode | stat.S_IXUSR)
    for rel in CLAUDE_SKILL_FILES:
        if f".claude/skills/{rel}" not in changes:
            continue
        src = CLAUDE_TEMPLATE_ROOT / "skills" / rel
        dst = claude_skills_dir / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        if dst.exists() and not versioned:
            _backup(dst, stamp)
        shutil.copy2(src, dst)
        # deliberately no chmod +x: skills are documents plus check_evidence.py, which is
        # invoked as `python3 .../check_evidence.py`, never executed directly.
    if ".gitignore" in changes:
        _append_gitignore(project)
    return "updated", changes


#: What a rollout ships, plus the script that decides how. A checkout that is missing
#: only other commits (docs, tests) still rolls out exactly what the remote would.
SHIPPED_PATHS = ("templates", "scripts/rollout_cursor_hooks.py")
FETCH_TIMEOUT_SECONDS = 20
#: Exit code: not 1, or a scheduled job would blame the projects for a checkout nobody pulled.
SOURCE_BEHIND = 3
#: Git exports these to hooks, and they override -C. The post-merge hook runs this script.
GIT_LOCATION_VARS = ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_COMMON_DIR",
                     "GIT_OBJECT_DIRECTORY", "GIT_NAMESPACE", "GIT_PREFIX")


def _git(*args: str) -> subprocess.CompletedProcess[str]:
    env = {k: v for k, v in os.environ.items() if k not in GIT_LOCATION_VARS}
    env["GIT_TERMINAL_PROMPT"] = "0"
    return subprocess.run(["git", "-C", str(REPO_ROOT), *args], env=env, text=True,
                          stdin=subprocess.DEVNULL, capture_output=True,
                          timeout=FETCH_TIMEOUT_SECONDS)


def source_state() -> tuple[str, str]:
    """("current" | "behind" | "unknown", explanation) for this checkout itself.

    A byte comparison says a project differs from these templates, not which side is
    newer. On 2026-12-27 a checkout three commits old called all 30 up-to-date projects
    "behind" and printed the --apply that would have put the old hooks back.

    "behind" needs both a missing commit that touches SHIPPED_PATHS and files that
    differ from the remote's: a branch that was squash-merged lacks the commit but
    ships the same bytes. "unknown" is an exported copy, a shallow clone, no remote,
    or no network, where nothing shows that the templates are old.
    """
    try:
        top = _git("rev-parse", "--show-toplevel")
        if top.returncode or Path(top.stdout.strip()).resolve() != REPO_ROOT:
            return "unknown", "it is not a git checkout"
        if _git("rev-parse", "--is-shallow-repository").stdout.strip() == "true":
            return "unknown", "it is a shallow clone"
        if _git("remote", "get-url", "origin").returncode:
            return "unknown", "it has no remote named origin"
        head = _git("symbolic-ref", "--short", "refs/remotes/origin/HEAD").stdout.strip()
        branch = head.removeprefix("origin/") or "master"
        upstream = f"refs/remotes/origin/{branch}"
        try:
            fetched = _git("fetch", "--quiet", "--no-tags", "origin",
                           f"+refs/heads/{branch}:{upstream}").returncode == 0
        except subprocess.TimeoutExpired:
            fetched = False
        missing = _git("rev-list", "--count", f"HEAD..{upstream}", "--", *SHIPPED_PATHS)
        if missing.returncode:
            return "unknown", f"origin/{branch} could not be read"
        count = int(missing.stdout)
        # Against the working tree, not HEAD: the files on disk are what gets copied.
        if count and _git("diff", "--quiet", upstream, "--", *SHIPPED_PATHS).returncode:
            return "behind", (f"origin/{branch} has {count} newer commit(s) that change "
                              "what the rollout ships")
        if not fetched:
            return "unknown", "origin could not be reached"
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        return "unknown", f"git failed: {type(exc).__name__}"
    return "current", ""


def stale_projects(root: Path) -> tuple[list[tuple[Path, list[str]]],
                                        list[tuple[Path, list[str]]], int]:
    """(stale, errored, total) for every discovered project under *root*.

    Nothing is written. This is the one definition of "a project is behind the
    templates", shared by --check, by verify.py's scorecard, and by the post-merge
    hook, so the three can never disagree about what current means.

    Merging a template change deploys nothing: the projects hold plain file copies.
    Three times in twelve days (2026-11-19, -20, -24) a hook fix sat on master while
    30 checkouts ran the version it replaced, and nothing anywhere reported it. The
    rollout tool could always have told us -- it just had no exit code, so no
    scheduled job and no human could ask it cheaply.
    """
    stale: list[tuple[Path, list[str]]] = []
    errored: list[tuple[Path, list[str]]] = []
    projects = discover(root)
    for project in projects:
        status, changes = install(project, apply=False, stamp="check")
        if status == "error":
            errored.append((project, changes))
        elif changes:
            stale.append((project, changes))
    return stale, errored, len(projects)


def _print_fix(stale: list[Path]) -> None:
    """The command that fixes each kind of stale project; --apply skips versioned ones."""
    if any(not is_versioned(project) for project in stale):
        print("run: python3 scripts/rollout_cursor_hooks.py --apply")
    for project in stale:
        if is_versioned(project):
            print(f"{project.name} versions these files: on a branch in a worktree of it, run "
                  "python3 scripts/rollout_cursor_hooks.py --project <worktree> --apply, "
                  "then open a pull request there")


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--root", type=Path, default=Path("~/code").expanduser())
    parser.add_argument("--apply", action="store_true", help="write changes (default: dry run)")
    parser.add_argument("--check", action="store_true",
                        help="report only projects that are behind, and exit non-zero "
                             "if any are (1 = stale, 2 = error, 3 = this checkout is "
                             "itself behind origin, so it cannot tell). For cron and CI.")
    parser.add_argument("--project", type=Path,
                        help="refresh this one checkout instead of scanning --root. The only "
                             "way to write to a versioned project (see VERSIONED_PROJECTS).")
    parser.add_argument("--allow-older", action="store_true",
                        help="with --apply: write even though this checkout is behind origin, "
                             "to put an older version back on purpose.")
    args = parser.parse_args()
    if args.allow_older and not args.apply:
        parser.error("--allow-older only means something with --apply.")
    if args.check and args.apply:
        parser.error("--check reports; it never writes. Drop one of --check/--apply.")
    if args.check and args.project:
        parser.error("--check scans the estate. For one checkout, use --project alone "
                     "(a dry run).")

    root = args.root.expanduser().resolve()
    if not args.project and not root.is_dir():
        parser.error(f"scan root does not exist: {root}")

    state, why = source_state()
    if state == "unknown":
        print(f"note: cannot confirm that {REPO_ROOT} is current: {why}", file=sys.stderr)
    elif state == "behind":
        print(f"{REPO_ROOT} is out of date: {why}.\n"
              "A project that differs from it may well be newer.\n"
              f"run: git -C {REPO_ROOT} pull --ff-only", file=sys.stderr)
        if args.check:
            return SOURCE_BEHIND
        if args.apply and not args.allow_older:
            print("nothing was written (--allow-older writes anyway)", file=sys.stderr)
            return SOURCE_BEHIND

    if args.check:
        stale, errored, total = stale_projects(root)
        for project, changes in errored:
            print(f"{'error':12} {project}: {', '.join(changes)}")
        for project, changes in stale:
            print(f"{'behind':12} {project}: {', '.join(changes)}")
        print(f"projects={total} current={total - len(stale) - len(errored)} "
              f"behind={len(stale)} error={len(errored)}")
        if errored:
            return 2
        if stale:
            _print_fix([project for project, _ in stale])
            return 1
        return 0

    stamp = time.strftime("%Y%m%d_%H%M%S")
    if args.project:
        project = args.project.expanduser().resolve()
        if not is_bootstrapped(project):
            parser.error(f"not a bootstrapped project: {project}")
        if project.name in EXCLUDED_PROJECTS or (project / OPT_OUT_MARKER).is_file():
            parser.error(f"excluded from the rollout: {project}")
        projects = [project]
    else:
        projects = discover(root)
    counts: dict[str, int] = {}
    for project in projects:
        needs_pr = not args.project and is_versioned(project)
        status, changes = install(project, apply=args.apply and not needs_pr, stamp=stamp)
        if needs_pr and status == "would-update":
            status = "needs-pr"
        counts[status] = counts.get(status, 0) + 1
        suffix = f": {', '.join(changes)}" if changes else ""
        print(f"{status:12} {project}{suffix}")
    print(f"projects={len(projects)} " + " ".join(f"{k}={v}" for k, v in sorted(counts.items())))
    return 1 if counts.get("error") else 0


if __name__ == "__main__":
    raise SystemExit(main())
