# ai-dev-workflow

How I develop software with Claude Code: the ideas, and the skills, hooks and scripts that
carry them out. It is a cleaned copy of my own setup, with my projects and machines taken
out. A snapshot to read and borrow from, not a maintained product.

## The ideas

1. **An idea becomes a spec before it becomes a repo.** Ideas go into a backlog as briefs.
   Claude interviews me in rounds of two-option questions, and a brief is only `ready` when it
   has checkable success criteria, an MVP list, a "not doing" list and no open question. A
   script checks that, not the model.
2. **One task per session.** Every turn re-reads the whole context, so long sessions cost more
   for the same work. In mine, turns past 150k tokens were 32% of the turns and 44% of the cost.
   At 150k a hook tells Claude to hand off.
3. **The handoff is a small file, not a summary of the chat.** It holds the next task only (at
   most 20 lines), and the next session is shown it automatically. Later tasks sit in a second
   file that isn't loaded.
4. **Rules a program can check go in hooks, not in prose.** Rules Claude had to remember got
   missed. A denied command comes back with the corrected command. `CLAUDE.md` keeps only what
   a hook can't see, and stays short, because it costs tokens in every session.
5. **I choose, Claude executes.** Questions come first, in one batch, with a recommendation.
   After that Claude branches, builds, tests, opens the PR, merges and releases. Choices it
   makes on the way are settled, not queued for my review.
6. **`DECISIONS.md` isn't a log.** An entry exists only if a later session would plausibly undo
   the choice, and be wrong. It holds what is true now; git has the history.
7. **Checks run on my machine.** `local-ci` runs a repo's `.local-ci` and posts a commit status
   to GitHub, so PRs are gated without paying for CI minutes. A pass on retry is marked flaky.
8. **Never wait on a slow job.** Long jobs go in a queue, and the task that needs the result is
   parked in a "night file" until it is ready.
9. **With good handoffs, sessions can run unattended.** Autopilot starts one headless session
   after another over the repos I pick and paces plan usage. It stops a repo when it needs me,
   or when sessions stop producing commits. It never deploys or touches production data.
10. **Past sessions stay searchable at no token cost.** A script, not a model, writes a digest
    of each session with secrets redacted; `recall search` greps them.

## The flow

```
idea ─/new-idea─> brief ─(questions answered)─> ready ─/start-project─> repo + first handoff
                                                                              │
        ┌─────────────────────────────────────────────────────────────────────┘
        v
   session: one task ─> PR ─> local-ci ─> merge ─> /handoff ─> /clear ─> next session
                                                  (by hand, or autopilot)
```

## Where to start reading

| To see | Read |
|---|---|
| A finished brief | `templates/project-backlog/_template/EXAMPLE.md` |
| How ideas are refined | `skills/new-idea/SKILL.md` |
| How a feature gets built and merged | `skills/github-development-workflow/SKILL.md` |
| How sessions hand over | `skills/handoff/SKILL.md` |
| The always-loaded rules | `workspace/CLAUDE.md`, `workspace/global-CLAUDE.md` |
| Why it is the way it is | `docs/DECISIONS.md` |

## What's here

- `skills/`: the skills above, plus `start-project`, `triage-backlog` and `engineering-principles`.
- `bin/backlog`: creates, checks and indexes briefs.
- `bin/handoff`: saves and shows handoffs, and syncs them between machines through a private repo.
- `bin/rules-hook`: the hooks: commit author, heavy and long jobs, the 150k handoff point.
- `bin/local-ci`: local checks as a GitHub commit status.
- `bin/machine-guard`: runs heavy jobs only with enough free disk, and reports a job a crash cut off.
- `bin/autopilot` (+ `autopilotlib/`, `jobs.py`): unattended sessions and the job queue.
- `bin/recall`: session digests, search and usage per week.
- `bin/statusline`: context against the 150k budget, and plan usage.
- `mods/quiet-footer`: hides the footer's hints.
- `templates/project-backlog/`: an empty backlog.

Each tool explains itself with `--help`. Run the tests with `python3 -m unittest discover -s tests`.

## Trying it

Reading and copying single pieces is the safest start: a skill is one Markdown file you can
put in `~/.claude/skills/<name>/SKILL.md`.

To install all of it (Linux with systemd, Python 3, `git`, `gh`, `tmux`, `jq`):

```bash
./install --check   # what it would change
./install
```

It links the skills, tools and `CLAUDE.md` files into place and merges hooks, a status line and
other settings into `~/.claude/settings.json` (the old file is kept as `settings.json.bak`).
Read these first:

- It assumes projects live at `~/organizations/<owner>/<repo>`.
- The rules are mine: Claude merges its own PRs by default, and commits need a GitHub noreply
  email (`RULES_HOOK_EMAIL` sets another address). Edit `workspace/` before installing.
- Autopilot runs Claude with nobody watching and uses up plan limits. Leave it off until the
  rest feels familiar.

## Credits

`engineering-principles` is adapted from pstack by Lauren Tan (MIT); see its `NOTICE.md`.
