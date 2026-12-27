---
name: triage-backlog
description: Review every brief in the project backlog and propose what to start next, what to finish, what to merge and what to archive. Use when the user types /triage-backlog, asks what to work on or build next from their ideas, or asks for a backlog review or cleanup.
---

# Triage backlog

A periodic review, so the backlog stays a short list of real options instead of a pile.
Propose; change nothing until the user picks.

1. **Load it.** `backlog check` (note any errors) and `backlog list`. Read every brief
   that isn't `archived`. Started projects leave the backlog (only `started/<name>.md`
   remains), so any brief still marked `started` is left over from before that rule.
2. **Sort it into a short report**, most useful first, one line per brief with the reason:
   - **Start next**: `ready` briefs, by `priority`, then smaller `effort`, then age.
   - **Close to ready**: `idea` briefs missing one or two of the ready rules (Summary,
     Problem, a success criterion, an MVP item, every open question answered); name them.
   - **Overlaps**: briefs that describe the same thing or one is part of another; say
     which should absorb which.
   - **Stale**: `idea` briefs not updated in 90+ days. Ask whether each still matters;
     never assume it doesn't.
   - **Left over**: a brief still marked `started`; offer to replace it with a
     `started/<name>.md` record (its repo has the spec in `docs/BRIEF.md`; check that it
     does first).
   - **Broken**: anything `backlog check` rejects, with the fix.
3. **Offer actions** as one batch (`AskUserQuestion`, multi-select where it fits): start
   one (the **start-project** skill), finish one (the **new-idea** skill), merge two,
   archive some, set priorities. Archiving needs the user's reason:
   `backlog set <name> archived --note "<reason>"`. A merge moves the absorbed brief's
   content and refs into the other and archives it with "merged into <other>".
4. **Apply only what was picked**, then `backlog index && backlog check`, commit
   (`brief: triage`) and push. Never delete a brief or a refs file, except a left-over `started` one the user agreed to remove.
5. **Report** what changed in a few lines, and the top one or two to start.
