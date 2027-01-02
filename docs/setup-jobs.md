# Set up the scheduled jobs

Nothing here runs by itself after a checkout or a merge. Each step is yours to run, and each has a removal command.

[Dagu](https://dagu.sh) runs the scripts and keeps their history. When a script finds something, it starts an Orca automation with `orca automations run`. That wakes one bot, which reads what is waiting with `agent-os changes take` and asks you on an Orca Item.

## 1. Skills

The bot and your agents need the skills. Link them where your agents look:

```sh
for dir in ~/.claude/skills ~/.agents/skills; do
  mkdir -p "$dir"
  for skill in whiteboard-first orca-decisions async-liaison; do ln -sfn "$PWD/skills/$skill" "$dir/$skill"; done
done
```

Remove: `rm ~/.claude/skills/<skill> ~/.agents/skills/<skill>`.

## 2. The Orca automations

The bot needs the `agent-os` command (`uv tool install --editable .` in the lasting clone). Pick the bot that should ask you (`orca bot list`), and create both automations from this checkout. They can use different bots.

```sh
never='0 4 29 2 *'
orca automations create --name "agent-os: GitHub changes" --bot "<bot>" --runs-in new \
  --trigger "$never" --disabled --prompt "$(cat automations/github-changes.md)"
orca automations create --name "agent-os: shadow review" --bot "<bot>" --runs-in new \
  --trigger "$never" --disabled --prompt "$(cat automations/shadow-review.md)"
```

The bot must be allowed to run `agent-os`, `gh` and `orca` without asking you. Otherwise each run stops at its first command until you approve it in the bot's chat.

Orca does not accept an automation without a trigger, so these have a schedule that is switched off. `orca automations run` starts a disabled automation all the same. Leave them disabled; the jobs decide when they run.

Put the two ids into `~/.agent-os/config.toml`. They are not secret:

```toml
[orca.automations]
github = "<id>"
shadow = "<id>"
```

Remove: delete those lines, then `orca automations remove <id>`. To change an existing automation instead, use `orca automations edit <id> --on none --trigger "$never" --disabled --prompt "$(cat automations/<file>.md)"`.

The review also needs `[vault] path` in `~/.agent-os/config.toml`, the Orca app running at night, and a signed-in `claude`. Check that one before you switch the job on, because an expired sign-in fails every prediction:

```sh
echo 'Say hi.' | claude -p --tools "" --safe-mode
```

## 3. Dagu

```sh
brew install dagu
AGENT_OS_REPO=~/path/to/a/lasting/clone scripts/install-dagu.sh   # copies the jobs, starts nothing
dagu start agent-os-github-watch                                  # one run by hand
dagu start agent-os-shadow-review                                 # reviews the last closed day
brew services start dagu                                          # schedules on, now and at every login
```

`AGENT_OS_REPO` should be a clone you keep, not a temporary worktree. Each run pulls it first, so merged changes take effect. The installed files hold paths on your machine and stay in Dagu's folder. History is at http://127.0.0.1:8080/ (Dagu asks you to create an admin account on the first visit).

Stop the schedules: `brew services stop dagu`. Remove the jobs: `scripts/install-dagu.sh --uninstall`.

## When the Mac sleeps

No job runs while the Mac is asleep, and Dagu does not make up for missed checks. The first check after it wakes compares with the last one that worked, so changes are found late but not lost. If something changed and changed back in between, you will not hear about it.

A check that is running when the Mac goes to sleep pauses with it. Its time limits (60 seconds per `gh` call, 5 minutes per job) pause too, so its run can look hours long in Dagu. A failed or timed-out read changes nothing in the local record.

The shadow review makes up for missed nights. Its job is scheduled every hour: the 23:00 run reviews the day, and the others exit at once unless a day is still due or something failed. If the Mac slept from Friday to Monday, the first run on Monday reviews the days in between, each with its own report. A rule you add before that run also counts for those earlier days.

Start Dagu with `brew services`, not in a terminal: its scheduler can stop itself after a long pause, and only the service starts it again.

To have the review done at night, keep the Mac awake and on power around 23:00. agent-os does not change power settings.

## When the bot does not handle something

Changes wait in the local database until the bot marks them done, so nothing is lost when Orca is closed or a run dies.

```sh
agent-os changes list                # waiting, taken by a run, or done
orca automations runs --id <id>      # what the bot's runs did
```

| The job says | Meaning | What happens next |
| --- | --- | --- |
| `no change, nobody woken` or `nothing due` | nothing waits | nothing |
| `bot started for N change(s)` | Orca accepted the run | the bot reads them |
| `the bot is still working` | a run is not over | no second run; after 2 hours it counts as dead |
| `the bot needs your approval or answer` (fails) | the run stands still until you answer in the bot's chat | no second run, however long it takes |
| `not handled by the last N run(s)` (fails) | the runs ended, but the changes are still open | another run after 8, 16, 32 minutes and so on, at most 6 hours apart |
| `orca automations ...` with an error (fails) | Orca is closed or refused | the next check tries again |

A change goes to one run at a time. If a run dies halfway, the changes it did not mark go to the next run, which looks for an existing Item before it adds one. To close a change yourself, run `agent-os changes done <id>`.
