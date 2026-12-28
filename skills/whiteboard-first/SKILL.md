---
name: whiteboard-first
description: Whiteboard first, then work. Before starting a task or PR, open its whiteboard (a JSON Canvas board in the owner's Obsidian vault) and write your plan there; keep it updated with reasoning and progress, and put reusable knowledge into cards. Use at the start of any task that takes more than a few minutes, and whenever your plan changes.
---

# Whiteboard first

The owner runs many agents at once and cannot read every transcript. Your board is how they see what you are doing: they read the top row and the lane headings, and agents that come after you read the details. Write on the board **before** you start changing code, then keep it current.

Each board is a JSON Canvas file in `<vault>/agent-os/boards/`. agent-os generates the top summary and the Checks, Timeline and Decisions lanes from GitHub and from decisions exported from Orca Items. The **Plan**, **Reasoning** and **Progress** lanes are yours. Regenerating a board never touches the notes you add.

## 1. Open the board before working

```sh
agent-os board open owner/repo#123      # creates or refreshes it; prints the path and an obsidian:// link
```

No PR yet? Open a board for the task. The command prints the board's path; use that path where the examples below say `owner/repo#123`:

```sh
agent-os board open --task "Retry webhook deliveries"   # boards/work-task-retry-webhook-deliveries.canvas
```

Once there is a PR, open its board and add a Progress note there that names the task board.

If the owner has adopted a template (`agent-os/templates/work.canvas`), a new board starts with its steps as `[] step` notes in your lanes. Follow them, or say in Reasoning why you are not.

## 2. Draw your process

Add one note per step. Keep the first line short, because it is what humans and the distiller read. Put details below it.

```sh
agent-os board note owner/repo#123 --lane plan --text "Reproduce the failing unit-tests job
Run pytest -k webhook locally with the CI Python version."

agent-os board note owner/repo#123 --lane reasoning --text "Retry belongs in the sender, not the queue
The queue already redelivers on crash; retrying there doubles deliveries."

agent-os board note owner/repo#123 --lane progress --text "Fix pushed, CI running
Commit 1a2b3c4 adds backoff; unit-tests green locally."
```

- **Plan:** the steps you intend to take, in order. Add a new note when the plan changes; don't rewrite history.
- **Reasoning:** the decisions you made and why, especially the alternatives you rejected.
- **Progress:** what is done, what is blocked, and what you are waiting on.

Notes in a lane are chained top to bottom. Use `--text -` to pipe longer Markdown from stdin.

## 3. Turn reusable knowledge into cards

When you learn something the next agent would otherwise rediscover, write a card:

```sh
agent-os card --title "unit-tests flake: webhook sender timeout" \
  --body "The webhook tests hit a 2 s timeout on CI runners under load. Re-run once before debugging; if it fails twice it is real." \
  --board owner/repo#123 --tag ci
```

Cards are Markdown notes in `<vault>/agent-os/cards/`, linked from every board you name with `--board`. Write them as standalone facts: what, when it applies, what to do.

## 4. Ask decisions in Orca, not on the board

The board shows decisions; it does not ask them. Ask the owner on an Orca Item, as the `orca-decisions` skill describes, and link the PR to it. The question and its answer then appear in the board's Decisions lane.

## Rules

- Write only through `agent-os board` and `agent-os card`. They keep the canvas valid and stay inside `<vault>/agent-os/`. Never edit other parts of the vault.
- Never put secrets, tokens or credentials on a board or card.
- Keep first lines under about 60 characters. `agent-os board distill` groups recurring first lines across boards into template proposals, so consistent wording ("Reproduce the failure", "Read the CI log") makes better templates.
