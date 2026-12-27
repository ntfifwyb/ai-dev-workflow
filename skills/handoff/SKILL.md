---
name: handoff
description: Write and save a Next session prompt for the current project, so the user can /clear and pick it up later (a SessionStart hook shows it again). Use when the user types /handoff, when a task is done and a next task exists (unfinished work, or one the user asked for), when the context is getting full, or when the user asks how to continue in a fresh session.
---

# Handoff

A fresh session costs far less per turn than a long one, because every turn re-reads the whole context. This hands the work to a fresh session without losing anything, even if the user never copies it.

Each project has these files outside the repo (so saving is never a commit to it). The handoff and later file sync between my machines by themselves (`handoff sync`; the night file stays local):

- **the handoff** (`handoff path`): the **next task only**, shown to every new session in the repo, so it must stay short. `handoff save` refuses one over 20 lines or 2,500 characters.
- **the later file** (`handoff later`): every task after that, one `- ` line each. It is never shown to an attended session; read it only to pick the next task. A task that can't be done unattended starts with what it needs: `- [needs the app running] screenshots of the menu`, `- [needs the owner's OK] delete the old bench builds`, `- [needs 2026-11-16-007-walk-as-read-loads] ...`. Untagged means any session, autopilot included, can take it, so tag every line you write that needs the user, a program on their desktop, a result not in yet, or a decision not made. Open-ended work (reverse engineering, an investigation) stays untagged: it can be done, if not finished, alone.
- **the night file** (`handoff night`): tasks parked until autopilot jobs (`autopilot add`) finish, one `- ` line each naming its job IDs (`2026-11-16-001-name`) and what to do with their results. The hook shows them every session, each marked ready, waiting or failed by its jobs.

After editing the later or night file, run `handoff check`: it lists each line no reader would see or read as meant (not a `- ` line, a needs tag spelled otherwise or not first, a job ID cut short or missing) and exits 1. The session-start hook and autopilot's screen and log flag the same lines; `handoff save` refuses a `Blocked:` line written any other way (`**Blocked:**`, `- blocked:`, empty).

## Steps

1. **Save the work where the next session can read it.** Commit and push work in progress (a draft PR is fine), or note what's undone in the PR description, an issue, or the README's "What's next". Never leave state only in this conversation.
2. **Pick the next task, or find there is none.** If the current one isn't finished, it stays the next task. Otherwise take the most useful line from the later file and remove it there, and delete lines that are done or no longer matter. Never hand off a task that waits on job results: park it in the night file and pick the next task that needs none; a ready night task (all its jobs done) comes first. If neither gives a task, there is no next task: go to **Nothing left** below.

   The later file holds only work the user asked for or agreed to (a brief's remaining items count, as does the unfinished part of a task). Never add follow-ups you thought of yourself: suggest them in your report and let the user decide. A finished project has no handoff until the user gives it a new task.
3. **Write the handoff and save it** with `handoff save` from the repo (stdin; it overwrites the previous handoff, which this one replaces):

   ```
   Project: ~/organizations/<owner>/<repo>
   Goal: <one sentence: what, and why it matters>
   State: <branch / PR #n / issue #n; what's done, what's not>
   Read first: <2–4 files or doc sections, only the ones that matter>
   Decided: <choices already made that must not be re-asked>
   Done when: <observable result: tests pass, PR merged, page shows X>
   Skill: <github-development-workflow, or none>
   Model: <opus, only when the task needs deep reasoning (a hard bug, a design); autopilot uses its own default otherwise>
   Blocked: <only when the next step needs the user: the question, answerable in one line>
   ```

   Point at the repo for details instead of copying them in (procedures belong in the repo's `CLAUDE.md` or docs, measurements in its docs): a long prompt brings the old context back. If `save` refuses, shorten it; don't work around the limit.
4. **Show it** to the user as one fenced block and say: "Saved. Run `/clear`, then say `continue`." The next session in this repo sees it automatically.

## Nothing left

When the task is finished and the later file is empty (parked night tasks don't count: they keep their file), don't write a handoff: delete the saved one and the empty later file (`rm "$(handoff path)"`, and the later file next to it), and end with "No handoff: <project> has nothing left to do." instead of a Next session block. `handoff list` shows every project with a saved handoff, its later count and whether it is blocked.

## Unattended (autopilot)

Under `autopilot` nobody reads the handoff before the next session starts, so the same steps run without asking: end every session with a saved handoff, or a deleted one when nothing is left (never an invented task, which would keep autopilot going on work nobody asked for). A `Blocked:` line stops autopilot for that project until the user answers it, so use it only for decisions that are truly theirs. Autopilot goes on through the later file too: with no handoff but untagged later tasks left, its next session is shown them by name and takes one; a `[needs …]` task waits for the user. A session that ends with nothing done while untagged tasks remain doesn't stop autopilot: it sends those tasks to one more session, on Opus, and stops only if that one does nothing too. So never end with nothing done while an untagged task remains: take one, or tag what it truly needs and take the next. Pending jobs block only the night file's tasks; autopilot runs them before its next session, and a night task whose job failed is work too (a PR's checks to fix). Under autopilot `local-ci push` queues a PR's checks as a job: park the merge in the night file and end the task, never wait (github-development-workflow §7). A session that changes neither the handoff nor the later file stops it for that project, so always save progress, even partial, before ending. Progress is counted in commits, though: 3 sessions in a row that move none of the repo's git refs also stop it, so when you're stuck, say why in a `Blocked:` line instead of saving another retry. Unattended sessions never deploy to production, change production data, or merge where a deploy follows the merge: they stop at the ready PR with a `Blocked:` line asking the user to merge and deploy.

Autopilot runs all the time on the machine it is enabled on; the user picks and unpicks its repos on `autopilot`'s screen (`a`, from every repo with a handoff or later tasks) at any time, the screen shows it live, and `autopilot summary` reports.
