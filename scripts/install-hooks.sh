#!/bin/sh
# Install the privacy pre-commit hook into this repository's own hooks directory
# (<git-common-dir>/hooks, shared by its worktrees).
#
# It deliberately ignores core.hooksPath: a global hooks path is shared by every
# repository on the machine and often holds symlinks to one dispatcher script, so
# copying a file there would replace that dispatcher for all repositories. A global
# dispatcher that forwards to .git/hooks/<name> will pick this hook up.
set -eu
root="$(git rev-parse --show-toplevel)"
common="$(git rev-parse --path-format=absolute --git-common-dir)"
target="$common/hooks/pre-commit"
mkdir -p "$common/hooks"
if [ -L "$target" ]; then
  echo "refusing: $target is a symlink; remove it first" >&2
  exit 1
fi
if [ -e "$target" ] && ! grep -q "agent_os.privacy_guard" "$target"; then
  echo "refusing: $target exists and is not the agent-os hook; merge it by hand" >&2
  exit 1
fi
cp "$root/scripts/pre-commit" "$target"
chmod +x "$target"
echo "installed $target"
hooks_path="$(git config --get core.hooksPath || true)"
if [ -n "$hooks_path" ]; then
  echo "note: core.hooksPath=$hooks_path; git runs hooks from there, so it must forward" \
       "pre-commit to .git/hooks/pre-commit for this hook to run"
fi
