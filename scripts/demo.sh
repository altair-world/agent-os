#!/bin/sh
# The whole flow on synthetic data in a temporary folder. Touches nothing of yours.
set -eu
cd "$(dirname "$0")/.."
demo="$(mktemp -d)"
trap 'rm -rf "$demo"' EXIT
mkdir -p "$demo/home" "$demo/vault"
cat > "$demo/home/config.toml" <<TOML
[vault]
path = "$demo/vault"
[orca]
command = "uv run --quiet python -m agent_os.demo orca"
TOML
agent_os() { uv run --quiet agent-os --home "$demo/home" "$@"; }
step() { printf '\n== %s\n' "$*"; }

step "Synthetic pull requests: a baseline, then a change"
agent_os demo --scenarios base changed | sed "s|$demo|<demo>|"

step "Decisions read from synthetic Orca Items"
agent_os decisions export 2>&1 | uv run --quiet python -c '
import json, sys
for line in sys.stdin:
    if not line.startswith("{"):
        print(line.strip()); continue
    d = json.loads(line)
    print("{ref:15} {status:9} asked {asked_at}  {question}".format(**d))
    print("{:15} recommended: {recommended} | answer: {answer} ({answered_at})".format("", **d))
'

step "Whiteboards and cards"
agent_os board sync | sed "s|$demo|<demo>|"
(cd "$demo/vault/agent-os" && ls boards cards)
