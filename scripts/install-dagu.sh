#!/bin/sh
# Register the agent-os DAGs with the local Dagu.
#
# Copies dags/*.yaml into Dagu's DAGs directory (from `dagu config`), filling in
# this checkout's path, the data directory and a PATH that finds the tools they call,
# then validates each DAG. The rendered files hold paths on this machine, so they
# live in Dagu's directory, never in the repository.
#
# It does not start anything: schedules run only while Dagu's scheduler runs.
#
# Usage: scripts/install-dagu.sh [--uninstall]
#   AGENT_OS_REPO=<checkout>  point the DAGs at another checkout (default: this one).
#                             Use a long-lived clone, not a temporary worktree.
set -eu

here="$(cd "$(dirname "$0")/.." && pwd)"
repo="${AGENT_OS_REPO:-$here}"
command -v dagu >/dev/null 2>&1 || { echo "dagu not found; install it with: brew install dagu" >&2; exit 1; }
dags_dir="$(dagu config 2>/dev/null | sed -n 's/^DAGs directory:[[:space:]]*//p')"
[ -n "$dags_dir" ] || { echo "could not read the DAGs directory from 'dagu config'" >&2; exit 1; }
mkdir -p "$dags_dir"

if [ "${1:-}" = "--uninstall" ]; then
  for f in "$here"/dags/*.yaml; do rm -f "$dags_dir/$(basename "$f")"; done
  echo "removed agent-os DAGs from $dags_dir"
  exit 0
fi

home="${AGENT_OS_HOME:-$HOME/.agent-os}"
path=""
# claude may need gcloud to refresh its sign-in; most setups do not have it.
for tool in uv gh orca claude gcloud; do
  bin="$(command -v "$tool" 2>/dev/null || true)"
  if [ -z "$bin" ]; then
    [ "$tool" = gcloud ] || echo "warning: $tool not found on PATH; the DAGs need it" >&2
    continue
  fi
  case ":$path:" in *":$(dirname "$bin"):"*) ;; *) path="${path:+$path:}$(dirname "$bin")" ;; esac
done
path="$path:/usr/bin:/bin:/usr/sbin:/sbin"

escape() { printf '%s' "$1" | sed 's/[&|\\]/\\&/g'; }
for f in "$here"/dags/*.yaml; do
  target="$dags_dir/$(basename "$f")"
  sed -e "s|__AGENT_OS_REPO__|$(escape "$repo")|g" \
      -e "s|__AGENT_OS_HOME__|$(escape "$home")|g" \
      -e "s|__PATH__|$(escape "$path")|g" "$f" > "$target"
  dagu validate "$target" >/dev/null 2>&1 || { echo "invalid DAG: $target" >&2; dagu validate "$target"; exit 1; }
  echo "registered $(basename "$f" .yaml) -> $target"
done

cat <<MSG

Dagu runs scheduled DAGs only while its scheduler is running.
  Start it now and at every login:   brew services start dagu
  Or run it in a terminal:           dagu start-all
  Run a job once by hand:            dagu start agent-os-github-watch
  Web UI with run history:           http://127.0.0.1:8080/  (Dagu binds to 127.0.0.1 by default)
MSG
