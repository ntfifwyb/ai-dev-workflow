# Decisions

What a later session might otherwise undo or ask again, with why. Not a log: git has the
history.
What earns an entry: github-development-workflow §1. `(Owner)`: only the owner changes it.

## This file

- **No decision waits for a review.** The owner never read the "pending review" list and says so when something should change. (Owner)

## Rules and skills

- **A rule a hook can check goes in `bin/rules-hook`, not in prose:** rules Claude had to remember were missed. Prose keeps only what a hook can't see. (Owner)
- **A heavy command outside machine-guard is denied with the fixed command, never rewritten silently.** (Owner)
- **Always-loaded files stay short:** they cost tokens in every session, so what a skill, `--help` or `ls` already says is cut. Safety rules stay loaded: when they apply can't be predicted. (Owner)
- **Details live in each tool's `--help`, one README line per tool.** README bullets had grown to ~1,000 words repeating it. (Owner)
- **No `model:` in github-development-workflow:** the session's model or a handoff's `Model:` line decides. (Owner)
- **Machine specs come from the SessionStart hook,** not a shared file, which described the wrong PC. (Owner)
- **Effort stays at `medium` on Opus 5.6:** low scores about the same but is only about 10% cheaper ($1.42 and $1.58 a task) and a little behind on Terminal-Bench.
- **The full suite runs once, in `local-ci push`;** a full run by hand before it only repeated it.

## Sessions and handoffs

- **Hand off at 150k tokens:** turns past it were 32% of turns and 44% of cost. The hook reminds at 150k and each 50k after, inside long turns too: a single reminder at a turn's end let some sessions reach 367k. (Owner)
- **A handoff exists only for a real next task;** Claude never queues follow-ups it thought of itself. Finished projects kept getting handoffs. (Owner)
- **Later tasks carry `[needs …]` tags, and untagged means doable unattended:** a session once called doable work "speculative" and stopped, so the tag decides, not the session's judgment. (Owner)
- **A drifted line counts the safe way while it is flagged** (`**Blocked:** x` still blocks): a stop nobody sees was the failure.
- **Handoffs, auto memory and digests share one private repo;** night files stay local, since jobs are per machine. No vault, note app or agent-written daily notes: nobody reads them and they go stale. (Owner)
- **Memory folders are linked per project, not set by `autoMemoryDirectory`:** that one setting would point every project at the same folder.

## autopilot

- **It runs on one machine only,** so nothing guards against two taking the same task. (Owner)
- **Picks are cleared when a run ends;** each start begins with picking. (Owner)
- **One session per repo per turn, and one open PR per repo;** checks first, then cut-off sessions, then ready night tasks, then new work. One busy repo used to hold the others back. (Owner)
- **Sessions end at the open PR;** its checks are a job. Waiting on `local-ci` held plan usage and the machine. (Owner)
- **Progress is a moved git ref, not a changed handoff:** a stuck session rewrites its handoff every time, so that guard never fired.
- **The week is paced by days left below 90%:** a flat weekly budget could be gone by Wednesday and ignored the owner's own use. The 5-hour window pauses a running session at the threshold, to leave room for an attended one. (Owner)
- **A refused login is the run's problem, not the repo's:** an expired login once showed as "the session changed neither the handoff …" and the watchdog kept re-picking the repo. One alert with the real error, then it waits.
- **No sudo in its sessions and jobs, by `NoNewPrivileges` in the unit,** not a separate user: that would need its own sign-ins and a copy of every repo. It stops slips, not a deliberate escape.
- **Unattended sessions never deploy, change production data, or merge where a deploy follows.** (Owner)
- **Telegram gets the bare status and the email the why.** (Owner)
- **Leftover worktrees after a crash are reported, never removed.**
- **The heartbeat is its own file and thread:** in the status file, a long job silenced it.

## Jobs and checks

- **No GitHub Actions; `local-ci` posts the status.** Development costs $0. (Owner)
- **A failure is retried once and a pass on retry is marked `Flaky:`,** never skipped: one flaky test sent sessions off to fix code that was fine. (Owner)
- **Jobs run at once, with no idle detection:** the machine is dedicated. (Owner)
- **Only `--timing` jobs wait for builds outside them;** other jobs build themselves.
- **machine-guard clears build folders unused for 3 days on every run,** with no timer: heavy jobs are what fill the drive, and all go through it.

## recall

- **Digests are written by a script, not by Claude:** no tokens, nothing summarised wrongly. Search is a regex: a few hundred KB needs no index.
- **Redaction goes by a token's shape, not its entropy,** which didn't separate `CamelCaseNames2` from 20 to 32 character tokens.
- **Cost is at API prices by exact model ID,** and an unknown model shows as unpriced: a prefix match had priced Opus 5.6 as Opus 5.
