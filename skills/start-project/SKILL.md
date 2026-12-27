---
name: start-project
description: Start a project from its brief in the project backlog — read the brief and its files, settle the last questions, create the GitHub repo, seed it with the spec, decisions and CLAUDE.md, remove the brief from the backlog, and hand off the first task. Use when the user types /start-project, or says to start, begin, kick off or create a project from the backlog.
---

# Start project

Turns `projects/<name>/brief.md` in the backlog (`backlog path`) into a real repo, so the
first working session starts from a spec instead of a conversation. The brief moves into
the new repo as `docs/BRIEF.md` and is removed from the backlog, which only holds projects
that haven't started.

## 1. Read and check

- Find the brief: `backlog path <name>` (`backlog list` if the name is unclear; ask if
  several match). Read it, every file in its `refs/`, and `notes.md` if present.
- **Check it against Anthropic's rules** (workspace `CLAUDE.md`, "Anthropic's rules come
  first"): read the current Usage Policy and terms, and confirm the brief's verdict still
  holds (write one if it has none). If the project isn't allowed, stop and say why.
- `backlog check <name>`. **Start only from a `ready` brief.** If it's still `idea`, show
  what `backlog check` says is missing and offer to finish it now (the **new-idea** skill).
  If the user insists on starting anyway, every open question becomes your own choice
  (step 2) and the brief is set ready first.
- If its status is `started` (an older brief), the repo already exists: stop, offer to
  continue there, and offer to remove the brief from the backlog as in step 4.

## 2. Settle what's left

- Ask only what changes what gets built and isn't in the brief, in the
  **github-development-workflow** style: one batch of 1–4 two-option questions, your
  recommendation first. Typical ones: repo visibility, the stack if **Decided** doesn't
  name one. Never re-ask anything under **Decided** or an answered open question.
- Repo: owner from the brief's `owner:`, name = the brief's folder name. Check the
  workspace layout (`~/organizations/CLAUDE.md`) for the owner's folder.

## 3. Create the repo

```bash
cd ~/organizations/<owner>
gh repo create <owner>/<name> --private --clone --description "<one-line summary>"
gh api -X PUT repos/<owner>/<name>/actions/permissions -F enabled=false   # $0 development
cd <name> && git config user.email   # must be the noreply address (workspace rule)
```

Seed it, in one commit straight to `main` (`Start from backlog brief`):

- `docs/BRIEF.md`: the brief as it stands, with a first line saying it was copied from the
  backlog on <date> and is now maintained here.
- `docs/refs/`: the brief's `refs/` files (skip anything over ~20 MB; list those as links).
- `docs/DECISIONS.md`: the **Decided** items and answers that pass github-development-workflow
  §1's test, in its format, `(Owner)` on the user's. The brief already holds the rest.
- `CLAUDE.md`, short: what the project is (the Summary), "the spec is `docs/BRIEF.md`;
  decisions are in `docs/DECISIONS.md`", the **Not doing** list and the **Constraints**
  verbatim, and anything repo-specific the user stated (merge policy, deploy target).
  Point at files instead of copying them.
- `README.md`: name, the Summary, and a "Status: not built yet; see docs/BRIEF.md" line.

No code, `.local-ci` or project structure yet: that's the first session's work, done
through the **github-development-workflow** skill.

## 4. Record it

- Backlog: once the seed commit is pushed (it holds the brief and refs),
  `backlog start <name> --repo <owner>/<name>` writes the short `started/<name>.md` record
  and removes the brief. Then `backlog index`, `backlog check`, `git add -A`, commit
  (`brief: start <name> (moved to <owner>/<name>)`) and push. Git history keeps the old copy.
- Toolkit: if the repo needs a rule or note of its own, add it under **Layout and naming** in
  `~/organizations/ai-dev-workflow/workspace/CLAUDE.md`, commit and push.

## 5. Hand off the first task

Write the handoff for the new repo with the **handoff** skill (run `handoff save` from
inside it): Goal from the Summary, Read first `docs/BRIEF.md` and `docs/DECISIONS.md`,
the first task from **First session**, Done when from the success criteria that task
covers, `Skill: github-development-workflow`, and the brief's remaining MVP items in
the later file (`handoff later`), one line each. Show it and say: "Saved. `cd ~/organizations/<owner>/<name>`, run `/clear`, then
say `continue`." If the user would rather go straight on, continue in this session instead.

Report: the repo link, what was seeded, and any choice you made that they would notice or that is costly to undo.
