# Set up the scheduled jobs

Nothing here runs by itself after a checkout or a merge. Each step is yours to run, and each has a removal command.

[Dagu](https://dagu.sh) runs the scripts and keeps their history. When a script finds something, it calls the webhook of an Orca automation, and that wakes one bot. The bot then asks you on an Orca Item.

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

### GitHub changes

Pick the bot that should ask you about pull requests (`orca bot list`), and create its automation from this checkout:

```sh
orca automations create --name "agent-os: GitHub changes" --bot "<bot>" --runs-in new \
  --on 'webhook.call where="body.source = agent-os" where="body.hook = github"' \
  --prompt "$(cat automations/github-changes.md)"
```

Then copy the address with **Copy URL** on the automation's card in Orca, and save it. The URL contains its own key, so it goes from the clipboard straight into `~/.agent-os/webhooks.json` (mode 600), not onto the command line:

```sh
pbpaste | agent-os wake set github
```

Remove: `agent-os wake unset github`, then `orca automations list` and `orca automations remove <id>`.

### Shadow review

The bot that raises missed predictions needs the `agent-os` command (`uv tool install --editable .` in the lasting clone). It can be the same bot or another one:

```sh
orca automations create --name "agent-os: shadow review" --bot "<bot>" --runs-in new \
  --on 'webhook.call where="body.source = agent-os" where="body.hook = shadow"' \
  --prompt "$(cat automations/shadow-review.md)"
pbpaste | agent-os wake set shadow      # after Copy URL on this automation's card
```

Remove: `agent-os wake unset shadow`, then `orca automations remove <id>`.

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

## When a wake does not arrive

The Dagu run fails with the reason, and the call stays in the local record:

```sh
agent-os wake list            # the last 50 calls and how they went
agent-os wake retry <id>      # send one again
```

| Status | Meaning | Next check |
| --- | --- | --- |
| `delivered` | Orca accepted the call | nothing |
| `failed` | not accepted: offline, webhook removed, server error | sends the same call again |
| `unconfirmed` | sent, but no answer came back, so the bot may be awake | leaves it; retry it yourself if no run shows up in `orca automations runs` |

A call about missed predictions is repeated also when it is `unconfirmed`, because the bot looks for an existing Item before it adds one.

A GitHub call holds only the kind of change, the PR reference and its link. It has no titles, check names or logs, because it passes through Orca's webhook service. A shadow review call holds the date and the ids of the misses.
