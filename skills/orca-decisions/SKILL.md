---
name: orca-decisions
description: Report progress and ask the owner for decisions through Orca Items. Use when a bot starts or finishes tracked work, when work is blocked, and before anything only the owner may decide (irreversible or costly steps, spending, publishing, messages to other people, trade-offs of scope or taste).
---

# Report and ask through Orca Items

The owner runs many agents and looks in one place: Orca's Items. One Item is one deliverable or one decision. Do not ask in chat, in a file or on a whiteboard, because the owner will not see it there.

Only a bot can write Items, from its own chat. If you are a worker, send your question or result to the bot that started you (`orca orchestration ask`, `worker_done`), and it updates the Item.

## One Item per piece of work

Look before you add:

```sh
orca bot item list --all --link pr:owner/repo#123
```

If an Item covers the work, use it. Otherwise:

```sh
orca bot item add --title '<the deliverable or decision>' --done-means '<how the owner can tell it is done>' --link pr:owner/repo#123
```

Always link the PR. The link is what puts the decision on the PR's whiteboard.

## Report

Write for someone who has not followed the work. First the result, then what it means for the owner, then what is left. Say what you checked and what you did not.

- Something worth reading later: `orca bot item comment <n> --text-file -`.
- Waiting for CI, a deploy or a person: `orca bot item set <n> --status waiting --note '<what it waits on>'`.
- Finished: `orca bot item done <n> --note '<result>'`, only when the done-means is met.

Do not post progress that changes nothing for the owner.

## Ask

Decide cheap, reversible things yourself and mention them in your report. Ask when the step is irreversible, costly or public, or when only the owner knows the answer.

```sh
orca bot item set <n> --status needs-you \
  --comment 'acme/api#60 moved sessions to Redis two releases ago. The old table has had no reads for 30 days and holds 2.1 GB. Rename first: a hidden reader would fail loudly, and renaming back takes seconds. If you do not answer, I keep the table.' \
  --ask 'Drop the unused sessions table before Friday?' \
  --option 'Drop it now | frees 2.1 GB; only a backup restores it' \
  --option 'Rename it first | drop it next release' \
  --option 'Keep it | no risk, the question comes back' \
  --recommended 2
```

- **Question:** one line under 140 characters. It must make sense without your session.
- **Context (`--comment`):** the facts needed to decide, why you recommend what you do, the worst plausible outcome, and whether it can be undone. If there is a deadline, say what you will do when it passes. For a risky step, that must be the safe choice.
- **Options:** two to four that exclude each other, each with its consequence. Include doing nothing when that is a real choice.
- **Recommendation:** always give one if you have one. A nightly review compares it with the answer, so be honest about risk.
- A new `--ask` replaces an unanswered one. Repeat the old question if it still matters.

Then go on with work that does not depend on the answer, or end your turn. The answer arrives as mail and wakes you.

An answer in the owner's own words counts as written, even when it matches no option. Do what it says and nothing beyond it. If the question goes away, set the Item back to in-progress with a comment that says why.
