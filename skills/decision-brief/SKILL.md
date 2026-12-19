---
name: decision-brief
description: File a decision brief with agent-os when you need the owner to decide something you should not decide alone (irreversible or costly actions, ambiguous requirements, trade-offs of taste or priority, spending money, anything public). Use instead of asking in chat or stopping to wait.
---

# Decision brief

The owner runs many agents and decides from one inbox. A brief tells them, in under a minute, what you need decided, what the choices cost and what you recommend. Every brief and its answer is kept as review material, so write it to be judged later.

## When to file

File a brief when the next step is one of these:

- irreversible or costly (deleting data, force-pushing shared branches, migrations, paid services, publishing anything);
- a trade-off only the owner can make (scope, priority, taste, risk appetite);
- a requirement that is ambiguous and the wrong guess wastes real work.

Do not file for things you can decide and undo cheaply. Decide those, and say so in your report.

## Format

Write the brief as JSON. `agent-os brief schema` prints the JSON Schema. Rules:

| Field | Rule |
| --- | --- |
| `title` | 120 characters max; names the thing being decided. |
| `bottom_line` | First and most important. One or two sentences: the decision you need and by when. The owner may read only this. |
| `situation` | The facts needed to decide: what happened, current state, links. No narrative of your process. |
| `options` | 2 to 5 mutually exclusive options, keys `A`, `B`, `C` ... in order. Each has a short `label` and its `consequences` (cost, time, what breaks, what it enables). Include doing nothing when it is a real choice. |
| `recommendation` | The option key you would pick. |
| `recommendation_why` | Why, in one to three sentences, tied to the consequences. |
| `risk_level` | `low`, `medium` or `high`: how bad the worst plausible outcome of your recommendation is. |
| `reversibility` | `reversible`, `costly` or `irreversible`. |
| `risk_notes` | What could go wrong and how it would be noticed or undone. |
| `deadline` | Required. ISO 8601 time after which you will proceed with the default. A time without an offset is the owner's local time. |
| `default_option` | Required. The option you will take if nobody answers by the deadline. For risky or irreversible choices, make the default the safe, do-nothing option. |
| `work_item` | The PR or item this is about, e.g. `owner/repo#123`. |
| `source` | Who you are, e.g. `claude-code:refactor-auth`. |
| `dedupe_key` | Stable key for this question, so filing it twice opens one brief. |
| `links` | http(s) URLs worth opening. |

Be honest about risk. A brief that hides risk to get a quick approval is the worst outcome, because nightly reviews compare its recommendation with what the owner chose.

## File it

`agent-os` must be on your PATH. The owner installs it with `uv tool install --editable <agent-os checkout>`. Pipe the JSON on stdin, so no brief file is left in the repository you are working in:

```sh
agent-os brief file --json - <<'JSON'
{ "title": "...", "bottom_line": "...", ... }
JSON
```

The command prints the brief id. If the dedupe key was already filed, it prints the existing id with `(existing)`. Validation errors list every problem at once; fix them and file again.

## Then keep working

Do not block on the answer. Continue with work that does not depend on it, or finish your turn and say which brief you are waiting on. Check the answer with:

```sh
agent-os brief show <id> --json     # status: open | decided | defaulted | withdrawn
```

When decided, `decision.option` is the chosen key and `decision.note` holds any modification. A `modify` decision means: take that option, changed as the note says. Once the deadline has passed without an answer, the next read (`brief show`, the dashboard or the watcher) records the status as `defaulted`, with `decision.option` set to your default. Proceed with it. A late answer is refused, so what you did and what the log says never disagree.

If the question goes away (CI recovered, PR closed), withdraw the brief:

```sh
agent-os brief withdraw <id> --reason "CI passed on rerun"
```

Once the result of the decision is known, record it. Outcomes make the review material useful:

```sh
agent-os brief outcome <id> --result good|mixed|bad --note "what happened"
```

## Example

```json
{
  "title": "Drop the legacy sessions table in acme/api",
  "bottom_line": "Approve dropping the unused sessions table before Friday's release, or keep it one more cycle.",
  "situation": "acme/api#88 moved sessions to Redis two releases ago. The table has had no reads for 30 days (query log attached). It holds 2.1 GB.",
  "options": [
    {"key": "A", "label": "Drop it in this release", "consequences": "Frees 2.1 GB; cannot be undone without the nightly backup."},
    {"key": "B", "label": "Rename it now, drop next release", "consequences": "Any hidden reader fails loudly but recoverably; one more cycle of storage."},
    {"key": "C", "label": "Keep it", "consequences": "No risk, no cleanup; the question comes back."}
  ],
  "recommendation": "B",
  "recommendation_why": "Renaming flushes out any reader we missed while staying reversible; the storage cost of one more cycle is small.",
  "risk_level": "medium",
  "reversibility": "reversible",
  "risk_notes": "If a hidden reader exists, it errors after the rename; renaming back restores it in seconds.",
  "deadline": "2026-12-20T17:00",
  "default_option": "C",
  "work_item": "acme/api#88",
  "source": "claude-code:api-cleanup",
  "dedupe_key": "acme/api#88:drop-sessions-table"
}
```
