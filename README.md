# agent-os

Local jobs and records for a solo builder who runs many coding agents in [Orca](https://www.onorca.dev/). Orca is the one overview and the one inbox: agents ask for decisions on Orca Items, and you answer there. agent-os does what Orca does not:

- checks your GitHub PRs and their CI with a script, and wakes an Orca bot when something needs you;
- exports your decisions from Orca Items into a local record;
- predicts your decisions every night with a local AI that has not seen your answers, and reports where it was wrong;
- draws a whiteboard per PR and per decision, and knowledge cards, in your Obsidian vault.

Everything runs on your machine, and the data stays there.

## Setup

Needs Python 3.12+, [uv](https://docs.astral.sh/uv/), a signed-in [GitHub CLI](https://cli.github.com/) (`gh auth status`) and the `orca` command that ships with the Orca app.

```sh
git clone https://github.com/altair-world/agent-os && cd agent-os
uv sync
uv run agent-os init         # creates ~/.agent-os/{config.toml,agent-os.db}
uv run agent-os collect      # first run records a baseline
scripts/install-hooks.sh     # pre-commit guard against committing runtime data
uv tool install --editable . # puts `agent-os` on PATH for agents in other repos
```

Then turn on the scheduled jobs, if you want them: [`docs/setup-jobs.md`](docs/setup-jobs.md).

To try it without touching your own data, run the demo. It uses synthetic PRs and Items in a temporary folder:

```sh
scripts/demo.sh
```

## Configuration

`~/.agent-os/config.toml` (template: [`src/agent_os/config.example.toml`](src/agent_os/config.example.toml)). `AGENT_OS_HOME` or `--home` points at another data directory.

- `[github]`: `include_authored`, `include_review_requested`, and `repos` / `orgs` to narrow the watch set (empty = every repo the account can see).
- `[vault] path`: your Obsidian vault. Empty means no boards.
- `[orca] command`: the Orca CLI, if it is not `orca` on `PATH`.
- `[orca.automations]`: the ids of the two automations that the jobs start.
- `[review]`: `claude_command` and `model` for the shadow review.

## Decisions

A bot asks on an Item with `orca bot item set <n> --status needs-you --ask ...`, and you answer in Orca. agent-os reads those Items with `orca bot list`, `orca bot item list` and `orca bot item show`. It never writes to your Items.

```sh
agent-os decisions export                       # every bot; JSON Lines on stdout
agent-os decisions export --since 2026-12-19    # only Items active since then (local time)
agent-os decisions export --bot Builder
```

Each question becomes one record in the `decisions` table: the question and its context, the options, the recommendation, your answer, the options it names (`picks`), and when it was asked and answered. An answer in your own words has no `picks`. The `status` is `answered`, `open`, `skipped`, or `unanswered` when the question was replaced or its Item closed. A later export updates records in place, and a decision that disappears from Orca is kept.

The export needs the Orca app running. It covers the bots on this computer, not bots on a paired one.

## Watching GitHub

`agent-os watch github` is one check: it compares your open PRs and their CI with the last check, and exits. [Dagu](https://dagu.sh) runs it every 10 minutes and keeps the history, failures included.

- **Nothing changed:** the check ends there. It makes no AI call and wakes nobody.
- **Something needs you:** CI failing on your PR, a review request, a merge conflict, or requested changes. The change is queued in the local database, and the check starts an Orca automation. The bot reads the queue with `agent-os changes take github`, looks at each PR, asks you on an Item, and marks the change with `agent-os changes done <id>`.
- **The same change again:** nothing happens. Every change has a key, such as the PR, the kind and the commit, and a key is queued once. A change that is over before the bot gets to it is closed.
- **The bot is still working:** no second run is started. New changes wait for it.
- **Orca is closed, or the run died:** the changes stay queued and a later check starts the bot again. Repeated runs that handle nothing are spaced further and further apart, and the Dagu run fails so that you can see it.

Other changes, such as new commits or CI passing again, are recorded and drawn on the PR's board without waking anybody.

Setup, removal and troubleshooting: [`docs/setup-jobs.md`](docs/setup-jobs.md).

## Shadow review

Every night at 23:00 a Dagu job runs `agent-os review run`. It reads the day's decisions from Orca and has `claude -p` predict each one on its own. Then a script compares the predictions with your answers.

- **What the AI sees:** the question, its context, the options and the agent's recommendation, as they stood when the question was asked, plus your rules. Your answer, later comments and later titles are not passed to it. It runs without tools, memory, settings or MCP servers, in an empty folder, so it cannot look them up.
- **What you get:** `<vault>/agent-os/reviews/<date>.md`, with each prediction next to your answer. It also counts how often you followed the agent's recommendation, because an AI that only repeats the recommendation would match that often. A day without decisions has no report.
- **Misses:** the job starts one Orca bot, which adds one Item per miss and asks whether there is a rule to learn. These Items are left out of the decision export, so they are never predicted themselves.
- **Rules:** `<vault>/agent-os/reviews/rules.md`, plain text about how you decide. You write it; agent-os only reads it.
- **Not compared:** the AI may abstain. A decision you answered in your own words, or one without options, is shown side by side but not scored.

The review only predicts and reports. It never acts on a decision.

If something fails, the report says so, the Dagu run fails, and the next hourly run finishes the rest: unread days, failed AI calls (for 7 days; an unusable reply is tried 3 times) and misses the bot has not raised yet. Nothing is predicted, reported or raised twice. To run a day by hand:

```sh
agent-os review run --date 2026-12-19
```

## Skills

| Skill | For |
| --- | --- |
| [`whiteboard-first`](skills/whiteboard-first/SKILL.md) | open a board and write the plan before starting work |
| [`orca-decisions`](skills/orca-decisions/SKILL.md) | how agents report and ask you to decide, through Orca Items |
| [`async-liaison`](skills/async-liaison/SKILL.md) | questions to other people: one Item per question, one existing Slack bot per workspace, and your approval of every message |

## Whiteboards and cards

Each PR and each decision gets a whiteboard: a [JSON Canvas 1.0](https://jsoncanvas.org/spec/1.0/) file in your Obsidian vault, under `<vault>/agent-os/boards/`. agent-os writes only inside `<vault>/agent-os/`. Every path is checked, and anything that resolves outside, including through `..` or a symlink, is refused.

- **Work board** (`work-github-<repo>-<n>.canvas`): a summary card on top for you (status, why, CI, review and merge, link). Below it are lanes for agents: **Checks**, **Timeline** (events, chained), **Decisions** (from Items that link the PR), then **Plan**, **Reasoning** and **Progress**, which agents fill in, and **Cards**.
- **Decision board** (`decision-item-<n>-<event>.canvas`): the question, its context, the options in a row (recommended in cyan, chosen in green) and your answer. An answered decision also gets a card in `cards/`.
- **Cards** (`<vault>/agent-os/cards/*.md`): reusable knowledge as Markdown notes with `source` / `captured` / `tags` frontmatter. They link to their boards with wikilinks, and boards embed them as file nodes.

Regenerating a board replaces only the nodes agent-os generated (their ids start with `ae05`). Notes added by agents or by you are kept, and their lanes grow to fit them.

```sh
agent-os board open owner/repo#123                       # create/refresh; prints the path and an obsidian:// link
agent-os board open --task "Retry webhook deliveries"    # work that has no PR yet
agent-os board note owner/repo#123 --lane plan --text "Reproduce the failure"
agent-os card --title "..." --body "..." --board owner/repo#123
agent-os board sync                                      # regenerate all boards
agent-os board validate path/to/board.canvas
agent-os board distill [--min-support 3]                 # template proposals from recurring steps
```

Agents follow [`skills/whiteboard-first/SKILL.md`](skills/whiteboard-first/SKILL.md): open the board and write the plan before touching code, then keep reasoning and progress current.

`board distill` reads every work board, normalizes the first line of each agent note, and keeps the steps that recur on at least `--min-support` boards. It writes a proposal canvas and an explanatory note to `<vault>/agent-os/templates/proposals/`. Nothing is applied. A proposal becomes the template for new boards only when you move it to `<vault>/agent-os/templates/work.canvas`.

## Architecture

![agent-os architecture: agents ask for decisions on Orca Items and you answer there; agent-os checks your GitHub PRs on a schedule and wakes an Orca bot when one needs you, reads your answers into a local database, has an AI predict your decisions every night and reports the misses, and draws whiteboards and cards into your Obsidian vault.](docs/architecture.svg)

Every work item has one status from a shared vocabulary: `failed`, `needs_you`, `running`, `waiting`. The adapter decides the mapping. For a PR: failing CI on your PR is `failed`; a review request, a merge conflict, requested changes or an approved green PR is `needs_you`; running checks is `running`; anything else is `waiting`.

## Adding a source adapter

1. Create `src/agent_os/sources/<name>.py` with a class that has `id`, `kind` and three methods (see `SourceAdapter` in [`sources/base.py`](src/agent_os/sources/base.py)):
   - `collect() -> CollectResult`: the current snapshot of every watched item. Set `complete=False` if the listing was truncated, so unseen items are not marked gone.
   - `state_key(snapshot) -> dict`: the fields whose change is a real state change (no timestamps).
   - `diff(old, new) -> list[EventDraft]`: what a change means. Mark events that need the owner's judgment with `needs_judgment=True`, and give them a `dedupe_key` so they fire once.
   - Optional `reconcile(old, new)`: carry facts the source reports only intermittently. GitHub uses it for its lazy `mergeable` state.
2. Register a factory in `FACTORIES` in [`sources/__init__.py`](src/agent_os/sources/__init__.py) and add a config section that turns it on.
3. Add synthetic fixtures and tests next to `tests/test_github_source.py`. Never record real responses.

## Privacy

The repository is public; your data is not. The database, logs, config and anything collected from GitHub or Orca live in `~/.agent-os/` (mode 700), outside git. The repo ships only `*.example` config and synthetic data with made-up names (`acme/widgets`, `octo-dev`).

`.gitignore` excludes runtime files.

Starting the bot sends no data: the command holds only the automation's id, and the bot reads the changes from the local database. The bot itself is an AI agent, so what it reads goes to its AI provider.

The shadow review sends your questions, their context and your rules to the AI provider behind your `claude` command. Your answers are not sent.

`python -m agent_os.privacy_guard` refuses commits that stage a database, data directory, log, real config, canvas, card, review or JSONL log, or a file with a home-directory path or token. It runs from `scripts/install-hooks.sh`, `.pre-commit-config.yaml`, the test suite and CI.

## Development

```sh
uv run pytest
uv run ruff check . && uv run ruff format --check .
```
