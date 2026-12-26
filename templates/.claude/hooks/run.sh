#!/usr/bin/env bash
# Dispatcher for the shared-memory hooks when they ship as a Claude Code plugin.
#
#   bash "${CLAUDE_PLUGIN_ROOT}/hooks/run.sh" <script>      (from hooks/hooks.json)
#
# The copied install (.claude/settings.json in a project) runs the same scripts through
# its own inline wrapper and never calls this file. Three doors, in order, all exit 0:
#
#   1. SHARED_MEMORY_HOOKS=0 -- someone configured who wants quiet.
#   2. Unconfigured -- the memory server is not set up for this person. Same test as the
#      copied wrapper, so the two installs agree on who has opted in (REQ-077).
#   3. Deferral -- the project still carries the COPIED hooks. Claude Code runs a
#      plugin's hook and a settings file's hook side by side, even when they do the same
#      thing, so without this every edit would queue twice, the Stop gate would block
#      twice, and recall would print two digests. The copy wins until the project is
#      migrated (its hook entries removed), because the copy is what the project chose.
#
# Fails open: anything unexpected exits 0 rather than erroring at the model, because
# Claude Code shows a non-zero exit from some hook events as a blocking error.

script=${1:-}
case "$script" in
  ''|*/*|.*) exit 0 ;;   # a bare file name in this directory, nothing else
esac

[ "${SHARED_MEMORY_HOOKS:-1}" = 0 ] && exit 0
[ -n "${ARANGO_HOSTS:-}" ] \
  || grep -Eqs '"arangodb-memory-mcp"[[:space:]]*:' "$HOME/.claude.json" "$HOME/.cursor/mcp.json" \
  || exit 0

here=$(CDPATH= cd -- "$(dirname -- "$0")" 2>/dev/null && pwd) || exit 0
[ -f "$here/$script" ] || exit 0

# The project Claude Code loaded settings from, then -- only when it is a linked git
# worktree, whose .git is a file -- the main checkout it was made from, where a copied
# install keeps its hooks. The git call is skipped otherwise: this runs on every Bash
# call, and an unconditional `git worktree list` here was measured as a per-call cost
# once already.
copied_in() {
  grep -Fqs ".claude/hooks/$script" "$1/.claude/settings.json" "$1/.claude/settings.local.json"
}
project=${CLAUDE_PROJECT_DIR:-}
if [ -n "$project" ]; then
  copied_in "$project" && exit 0
  if [ -f "$project/.git" ]; then
    main=$(git -C "$project" worktree list --porcelain 2>/dev/null </dev/null \
           | sed -n '1s/^worktree //p')
    [ -n "$main" ] && copied_in "$main" && exit 0
  fi
fi

case "$script" in
  *.sh) exec bash "$here/$script" ;;
  *)    exec python3 "$here/$script" ;;
esac
