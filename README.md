# agent-os

A local-first "personal agent OS" for a solo builder who runs many coding agents. One page shows the state of everything; enter a row, look, exit back to the overview.

Today it watches GitHub: your open PRs, PRs that request your review, and the CI on both. Agents ask you for decisions through structured briefs in the same page, and every decision goes into an append-only log. Everything runs on your machine, and the data stays there.

## Setup

Needs Python 3.12+, [uv](https://docs.astral.sh/uv/) and a signed-in [GitHub CLI](https://cli.github.com/) (`gh auth status`).

```sh
git clone https://github.com/altair-world/agent-os && cd agent-os
uv sync
uv run agent-os init         # creates ~/.agent-os/{config.toml,agent-os.db}
uv run agent-os collect      # first run records a baseline
uv run agent-os serve        # http://127.0.0.1:8377/
scripts/install-hooks.sh     # pre-commit guard against committing runtime data
uv tool install --editable . # puts `agent-os` on PATH for agents in other repos
```

To try it without touching your own data, seed a throwaway home with synthetic PRs and serve it:

```sh
uv run agent-os --home /tmp/agent-os-demo demo --scenarios base changed
uv run agent-os --home /tmp/agent-os-demo serve
```

## Configuration

`~/.agent-os/config.toml` (template: [`src/agent_os/config.example.toml`](src/agent_os/config.example.toml)). `AGENT_OS_HOME` or `--home` points at another data directory.

- `[github]`: `include_authored`, `include_review_requested`, and `repos` / `orgs` to narrow the watch set (empty = every repo the account can see).
- `[dashboard]`: `port` and `refresh_seconds`. The host is always 127.0.0.1.

## Decisions

Agents ask for decisions with a **decision brief**, a fixed format modelled on a staff brief:

1. **Bottom line** first: what needs deciding, in a sentence or two.
2. **Situation:** the facts needed to decide.
3. **Options** A, B, C …, each with its consequences.
4. **Recommendation** and why.
5. **Risk** (`low` / `medium` / `high`) and **reversibility** (`reversible` / `costly` / `irreversible`).
6. **Deadline** and the **default** the agent takes if nobody answers.

Briefs show up in the **Decision inbox** at the top of the dashboard, sorted by risk, then deadline. Expanding one shows the whole brief with **Approve** (take the recommendation), **Pick selected option**, or **Modify with note** (take an option, changed as the note says). Deciding collapses the row and refreshes the counts in place.

Every filing, decision, default, withdrawal and outcome is appended to `decision_log` with its full context: the brief as filed, the options, the agent's recommendation, your choice and reason, and timestamps. SQLite triggers refuse `UPDATE` and `DELETE` on it. `agent-os log` exports it as JSON Lines for review.

```sh
agent-os brief file --json brief.json        # agents file briefs (or --json - for stdin)
agent-os brief list | show <id> [--json]
agent-os brief decide <id> --approve | --pick B | --modify B --note "..."
agent-os brief outcome <id> --result good|mixed|bad --note "..."
agent-os brief withdraw <id> --reason "..."
agent-os brief import                        # open briefs for failing CI, review requests, conflicts
agent-os brief expire                        # apply defaults past their deadline (every read does this too)
agent-os brief schema                        # JSON Schema for the brief
```

Agents learn the format from the Claude Code skill [`skills/decision-brief/SKILL.md`](skills/decision-brief/SKILL.md). Copy or symlink it into `~/.claude/skills/` or a project's `.claude/skills/`. A brief with a `dedupe_key` is filed once, however often an agent retries. The importer uses the same keys as the collector's events, so a CI failure or review request opens one brief, whichever path reaches it first.

## Whiteboards and cards

Each work item and each decision gets a whiteboard: a [JSON Canvas 1.0](https://jsoncanvas.org/spec/1.0/) file in your Obsidian vault, under `<vault>/agent-os/boards/`. Set `[vault] path` in the config. agent-os writes only inside `<vault>/agent-os/`. Every path is checked, and anything that resolves outside, including through `..` or a symlink, is refused.

- **Work board** (`work-github-<repo>-<n>.canvas`): a summary card on top for you (status, why, CI, review and merge, link). Below it are lanes for agents: **Checks**, **Timeline** (events, chained), **Decisions** (linked to their decision boards), then **Plan**, **Reasoning** and **Progress**, which agents fill in, and **Cards**.
- **Decision board** (`decision-<id>.canvas`): bottom line, situation, the options in a row (recommended in cyan, chosen in green), recommendation, risk and deadline, your decision, and the outcome. Once decided, a precedent card goes into `cards/`.
- **Cards** (`<vault>/agent-os/cards/*.md`): reusable knowledge as Markdown notes with `source` / `captured` / `tags` frontmatter. They link to their boards with wikilinks, and boards embed them as file nodes.

Regenerating a board replaces only the nodes agent-os generated (their ids start with `ae05`). Notes added by agents or by you are kept, and their lanes grow to fit them. Rows on the dashboard link to their board through `obsidian://` URLs.

```sh
agent-os board open owner/repo#123                       # create/refresh; prints the path and an obsidian:// link
agent-os board note owner/repo#123 --lane plan --text "Reproduce the failure"
agent-os card --title "..." --body "..." --board owner/repo#123
agent-os board sync                                      # regenerate all boards
agent-os board validate path/to/board.canvas
agent-os board distill [--min-support 3]                 # template proposals from recurring steps
```

Agents follow [`skills/whiteboard-first/SKILL.md`](skills/whiteboard-first/SKILL.md): open the board and write the plan before touching code, then keep reasoning and progress current.

`board distill` reads every work board, normalizes the first line of each agent note, and keeps the steps that recur on at least `--min-support` boards. It writes a proposal canvas and an explanatory note to `<vault>/agent-os/templates/proposals/`. Nothing is applied. A proposal becomes the template for new boards only when you move it to `<vault>/agent-os/templates/work.canvas`.

## Watchers (Dagu)

Waiting is done by scheduled, deterministic scripts, so no agent blocks on an external reply. [Dagu](https://dagu.sh) runs them and keeps their run history, which cron does not.

`agent-os watch github` is one watcher run. It collects, diffs against stored state, and exits. If nothing changed, nothing happens: **zero AI calls**, logged as `watch github: no state change; ai_calls=0`. For each new event that needs judgment (a CI failure on your PR, a review request, a merge conflict, requested changes), it:

1. checks whether a brief with that event's dedupe key already exists. If one does, nothing is sent and no AI is woken. This is the one stable outbound interface, so the same event never produces two briefs;
2. drafts the brief from a deterministic template and wakes `claude -p` **once** to sharpen the wording (`[ai] max_wakes_per_run` caps this). The template keeps control of the dedupe key, deadline, default and links. If the reply is unusable, the template is filed;
3. files it into the decision inbox.

A run also applies defaults past their deadline, withdraws the watcher's own briefs whose condition cleared (CI green again, request gone, PR merged), and refreshes the affected boards. Every run is a `watch_runs` row. Every wake is a `wakes` row with its reason, tokens and cost. The dashboard shows the last run and a 24-hour summary: runs, runs with zero AI calls, wakes, tokens.

`claude -p` runs with `--tools ""`, `--strict-mcp-config` and `--no-session-persistence`, in an empty temp directory, on your own `claude` login. No API key is stored anywhere.

```sh
brew install dagu
scripts/install-dagu.sh          # renders dags/*.yaml into Dagu's DAGs dir and validates them
brew services start dagu         # scheduler + UI now and at every login (launchd)
dagu start agent-os-github-watch # one run by hand; history at http://127.0.0.1:8080/
```

`install-dagu.sh` fills in this checkout's path, the data directory and a `PATH` that finds `uv`, `gh` and `claude`. The rendered files hold paths on your machine, so they stay in Dagu's directory, outside git. Set `AGENT_OS_REPO=~/path/to/long-lived/clone` to point the DAGs at a clone that outlives worktrees. Each run first does `git pull --ff-only` there, so merged PRs take effect. Dagu binds to 127.0.0.1 by default. On first visit, its UI asks you to create an admin account; alternatively, set `auth.mode: none` in `~/.config/dagu/config.yaml`. `scripts/install-dagu.sh --uninstall` removes the DAGs.

## Architecture

```
  Dagu schedule ──> agent-os watch github  (*/10 min; diff, exit; claude -p only on judgment)
                     │
            gh api graphql (one search per role/scope)
                     │
 ┌───────────────────▼──────────────────┐
 │ source adapters (sources/*.py)       │  collect() -> snapshots
 │   github  · (orca, claude, linear …) │  diff(old, new) -> events
 └───────────────────┬──────────────────┘
                     │
 ┌───────────────────▼──────────────────┐
 │ collector (collect.py)               │  store snapshot, diff against last
 │   baseline on first run              │  state, record events once
 └───────────────────┬──────────────────┘   (dedupe key per event)
                     │
        ~/.agent-os/agent-os.db (SQLite, WAL)
        sources · work_items · events · collect_runs
                     │
        decisions/: briefs · decision_log (append-only)
          ▲ agents: agent-os brief file        ▲ importer: events -> briefs
                     │
        boards/: JSON Canvas boards + cards -> <vault>/agent-os/ (only there)
                     │
 ┌───────────────────▼──────────────────┐
 │ dashboard (web/, FastAPI + HTMX)     │  one page: counts, decision inbox,
 │   127.0.0.1 only                     │  one row per item, expand in place,
 └──────────────────────────────────────┘  decide, live refresh
```

Every work item has one status from a shared vocabulary: `failed`, `needs_you`, `running`, `waiting`. The top counts sum these. The adapter decides the mapping. For a PR: failing CI on your PR is `failed`; a review request, a merge conflict, requested changes or an approved green PR is `needs_you`; running checks is `running`; anything else is `waiting`.

The dashboard polls one fragment every `refresh_seconds`. It sends the ids of expanded rows, so they stay open, and it skips a refresh while you are typing. Esc collapses open rows.

## Adding a source adapter

1. Create `src/agent_os/sources/<name>.py` with a class that has `id`, `kind` and three methods (see `SourceAdapter` in [`sources/base.py`](src/agent_os/sources/base.py)):
   - `collect() -> CollectResult`: the current snapshot of every watched item. Set `complete=False` if the listing was truncated, so unseen items are not marked gone.
   - `state_key(snapshot) -> dict`: the fields whose change is a real state change (no timestamps).
   - `diff(old, new) -> list[EventDraft]`: what a change means. Mark events that need the owner's judgment with `needs_judgment=True`, and give them a `dedupe_key` so they fire once.
   - Optional `reconcile(old, new)`: carry facts the source reports only intermittently. GitHub uses it for its lazy `mergeable` state.
2. Register a factory in `FACTORIES` in [`sources/__init__.py`](src/agent_os/sources/__init__.py) and add a config section that turns it on.
3. Add synthetic fixtures and tests next to `tests/test_github_source.py`. Never record real responses.

## Privacy

The repository is public; your data is not. The database, logs, config and anything collected from GitHub live in `~/.agent-os/` (mode 700), outside git. The repo ships only `*.example` config and synthetic data with made-up names (`acme/widgets`, `octo-dev`).

`.gitignore` excludes runtime files. `python -m agent_os.privacy_guard` refuses commits that stage a database, data directory, log, real config, canvas or JSONL log, or a file with a home-directory path or token. It runs from `scripts/install-hooks.sh`, `.pre-commit-config.yaml`, the test suite and CI.

The dashboard binds to 127.0.0.1 and has no auth. It refuses requests whose `Host` is not local (DNS rebinding), and refuses state-changing requests without the HTMX header and a same-origin `Origin` (cross-site forms).

## Development

```sh
uv run pytest
uv run ruff check . && uv run ruff format --check .
```
