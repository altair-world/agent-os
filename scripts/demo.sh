#!/bin/sh
# The whole flow on synthetic data in a temporary folder. Touches nothing of yours.
set -eu
cd "$(dirname "$0")/.."
demo="$(cd "$(mktemp -d)" && pwd -P)"
trap 'rm -rf "$demo"' EXIT
export DEMO_RUNS="$demo/runs.json"   # does not exist yet: Orca is closed
mkdir -p "$demo/home" "$demo/vault"
cat > "$demo/home/config.toml" <<TOML
[vault]
path = "$demo/vault"
[orca]
command = "uv run --quiet python -m agent_os.demo orca"
[orca.automations]
github = "demo-github"
shadow = "demo-shadow"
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
step() { printf '\n== %s\n' "$*"; }

step "First check: a baseline. Second check: nothing changed"
echo base > "$demo/scenario"
agent_os watch github
agent_os watch github

step "CI breaks and a review is requested, but Orca is closed: the changes wait"
echo changed > "$demo/scenario"
agent_os watch github 2>&1 || echo "exit code $? (the Dagu run fails)"

step "Orca is open again: the bot is started once, and left alone while it works"
echo '[]' > "$DEMO_RUNS"
agent_os watch github
agent_os watch github

step "What the bot runs: read the changes, mark them handled. A second reader gets nothing"
agent_os changes take github
agent_os changes take github 2>&1
agent_os changes done 1 2
uv run --quiet python -m agent_os.demo end-run

step "Nothing is left, so nobody is started"
agent_os watch github
agent_os changes list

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

step "Shadow review of a synthetic day: predict, compare, report, start the bot"
agent_os review run --date 2026-12-19

step "The same day again: same report, no second run"
agent_os review run --date 2026-12-19

step "The report, and what the bot turns into an Item"
cat "$demo/vault/agent-os/reviews/2026-12-19.md"
agent_os changes take shadow

step "A day without decisions"
agent_os review run --date 2026-12-18
