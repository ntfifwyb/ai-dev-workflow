---
name: new-idea
description: Capture a project idea as a brief in the project backlog, or refine an existing brief until it's ready to start. Use when the user types /new-idea, says they have an idea for a project, asks to add something to the backlog, or asks to work on, fill in or finish a brief.
---

# New idea

The backlog (`backlog path`; usually `~/organizations/project-backlog`) holds one brief
per project that doesn't exist yet. A good brief lets a future session start the project
with no other context. Read the backlog's `CLAUDE.md` first: its rules apply.

## Capture

1. **Find the backlog.** If `backlog path` fails, there isn't one yet: offer to create it
   (`backlog init ~/organizations/project-backlog --github <you>/project-backlog`)
   and continue once the user agrees.
2. **Let the user talk first.** If they've only named the idea, ask them to describe it in
   their own words, however roughly. Don't interview before you've heard the idea.
3. **Check it against Anthropic's rules** (workspace `CLAUDE.md`, "Anthropic's rules come
   first"): read the current Usage Policy and terms, and tell the user whether the idea is
   allowed, allowed with limits, or not allowed. Write the verdict in the brief. Don't
   capture a project that isn't allowed; offer a version that is. Then **check for
   overlap**: `backlog list`; if an existing brief covers the same thing,
   offer to add to it instead of creating a second one.
4. **Name it.** The folder name is the future repo name: lowercase, kebab-case, the
   project's full name, never an abbreviation. Suggest one; the user may change it. Then
   `backlog new <name> --title "<Title>"`.
5. **Write down what they said**, in the template's sections. Their words decide what goes
   in; the template only decides where. Delete the hint comments in every section you fill.

## Refine

6. **Ask in rounds.** Each round is one `AskUserQuestion` call with up to 4 questions,
   each with two options: a short label, a one-line consequence, your recommendation
   first and marked "(Recommended)". Ask only about things that change what gets built.
   Go roughly in this order, a topic per round or two:
   - success criteria, MVP scope, "not doing", constraints. For success criteria, offer
     concrete, checkable candidates ("When X, Y within Z") and write only the ones the
     user picks or words;
   - content and flow (for a course: lesson order, format, checks, length);
   - look and feel (type, colors, motion, layout);
   - stack and tooling, hosting, license, analytics, languages, accessibility;
   - whatever is still open after that.
   Read free-text answers closely: a note on an option can add or change a requirement.
7. **Record after every round.** Write the answers into the brief (Scope, Not doing,
   Constraints, Decided, a ticked `- [x] Question? → Answer` line under Open questions),
   fix anything an answer contradicts, add a Log line, then `backlog index && backlog
   check`, commit and push. A round's answers are never left only in the conversation.
8. **Keep going without asking.** Don't end a round with "Another round?" or "Mark ready?":
   go straight to the next round with new topics, and never re-ask a settled question. The
   user stops or marks ready by typing it under Other on any question; follow that at once.
9. **Don't invent.** Anything the user doesn't know yet goes under **Open questions** as an
   unticked box, with the options if you have them. Your suggestions are never **Decided**
   until the user says so. A brief at `idea` can be rough: stop when the user wants to stop.
10. **Keep material with the brief.** Attachments and downloads go in `projects/<name>/refs/`
   (descriptive file names), each listed under **References** with one line on why it
   matters. Never put secrets, passwords, ID documents or other people's private data in: the
   backlog is read into many sessions.
11. **Ready.** When no question left would change what gets built, don't invent filler
   rounds: mark the brief ready yourself with `backlog set <name> ready` and tell the user.
   It refuses, listing what's missing (summary, problem, success criteria, an MVP, every
   open question answered), if the brief isn't; then ask about exactly what it lists. Also
   mark ready at once when the user says so.

## Save

12. `backlog index && backlog check`, then commit to `main` (`brief: add <name>`,
    `brief: <name> answers`, `brief: <name> ready`) and push. Briefs don't go through PRs.
13. **Report** in two or three lines: the brief's path and status, and, if it isn't ready,
    exactly what's still missing (from `backlog check`). Offer `/start-project <name>`
    when it's ready.
