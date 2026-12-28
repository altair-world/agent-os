#!/bin/sh
# The whole flow on synthetic data in a temporary folder. Touches nothing of yours.
set -eu
cd "$(dirname "$0")/.."
demo="$(cd "$(mktemp -d)" && pwd -P)"
receiver=""
trap '[ -z "$receiver" ] || { kill "$receiver"; wait "$receiver" || true; } 2>/dev/null; rm -rf "$demo"' EXIT
mkdir -p "$demo/home" "$demo/vault"
cat > "$demo/home/config.toml" <<TOML
[vault]
path = "$demo/vault"
[orca]
command = "uv run --quiet python -m agent_os.demo orca"
[review]
claude_command = "uv run --quiet --project $PWD python -m agent_os.demo claude"
[github]
gh_command = "$demo/gh"
TOML
cat > "$demo/gh" <<'SH'
#!/bin/sh
exec uv run --quiet python -m agent_os.demo gh "$(cat "$(dirname "$0")/scenario")" "$@"
SH
chmod +x "$demo/gh"
agent_os() { uv run --quiet agent-os --home "$demo/home" "$@"; }
start_receiver() {
  .venv/bin/python -m agent_os.demo receiver "$port" & receiver=$!
  until curl -s -o /dev/null "http://127.0.0.1:$port"; do sleep 0.1; done
}
step() { printf '\n== %s\n' "$*"; }

port="$(uv run --quiet python -c 'import socket; s = socket.socket(); s.bind(("127.0.0.1", 0)); print(s.getsockname()[1])')"
echo "http://127.0.0.1:$port/hook" | agent_os wake set github

step "First check: a baseline. Second check: nothing changed"
echo base > "$demo/scenario"
agent_os watch github
agent_os watch github

step "CI breaks and a review is requested, but the webhook is down"
echo changed > "$demo/scenario"
agent_os watch github 2>&1 || echo "exit code $? (the Dagu run fails)"
agent_os wake list

step "The webhook is back: the same call arrives. Then nothing is left to send"
start_receiver
agent_os watch github
agent_os watch github
agent_os wake list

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

step "Shadow review of a synthetic day: predict, compare, report, wake the bot"
echo "http://127.0.0.1:$port/hook" | agent_os wake set shadow
agent_os review run --date 2026-12-19

step "The same day again: same report, no second call"
agent_os review run --date 2026-12-19

step "The report, and what the bot turns into an Item"
cat "$demo/vault/agent-os/reviews/2026-12-19.md"
agent_os review mismatches 2026-12-19

step "A day without decisions"
agent_os review run --date 2026-12-18
