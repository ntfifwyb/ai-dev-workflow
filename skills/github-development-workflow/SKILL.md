---
name: github-development-workflow
description: Build a product or feature end to end in a GitHub repository — quick A/B requirement questions first, then autonomous work with one focused PR per feature, tests plus live verification, docs and changelog kept current, local CI instead of GitHub Actions, self-merge when checks pass (unless the repo forbids it), and a tagged release for each shipped feature or fix. Use when implementing repository changes that should go through a PR, especially when the user steers via short choices and hands off execution.
---

# GitHub Development Workflow

The user steers through quick two-option choices; you own execution end to end — branch, build, test, document, PR, merge, release, verify. Use `git` locally and `gh` for GitHub. Apply the **engineering-principles** skill while designing, debugging, testing, and verifying.

## 0. Authorization — read first

Repository guidance (`CLAUDE.md`, `AGENTS.md`, `CONTRIBUTING.md`, docs) always takes precedence over this skill. Resolve these two permissions before starting, and state them in your first progress line:

- **Merge:** allowed by default. Not allowed if repo guidance forbids self-merge (e.g. "stop and wait for review"), branch protection requires an approving review, or the user said not to in this session. A project opts out of self-merge only when the user says so, and its `CLAUDE.md` then says it explicitly. When not allowed, stop at a ready PR and report.
- **Release:** follows the merge permission. If you may merge, you may tag and release the merged change. If the repo has no release process (no tags, no release script), don't invent one; ask once whether to set one up.

The user can override either in conversation at any time; the latest instruction wins.

## 1. Ask A/B questions before building

Before any development on a new product or feature:

- Read the existing code and docs first, so questions are about real choices, not things you can look up.
- Batch 1–4 questions in one prompt (`AskUserQuestion`). Each has **two** options with a one-line consequence; put your recommendation first and mark it "(Recommended)".
- Ask only what changes what you build (behavior, strength of an interruption, configurability, how it interacts with existing features). Pick conventional defaults yourself and mention them.
- Don't re-ask decisions already made: check `docs/DECISIONS.md` first (below).

Once the answers are in, work autonomously and post a short progress line at each milestone ("branch created; adding settings", "tests pass; updating docs").

**Mid-build choices:** if a genuine product question comes up later, don't stop. Apply your recommended option and keep going. It is settled: nothing waits for the user's review, and nothing is marked as if it did; they say so when they want something changed. Name in your report only a choice they would notice or that is costly to undo. Things that are irreversible or outside the repo (deleting user data, publishing somewhere new, spending money) still wait for an answer.

**`docs/DECISIONS.md`** has one reader: a later session about to undo or re-ask something it can't see the reason for. It is not a log (git and the PRs are) and not a review queue.

- **Write an entry only if** a capable session reading just the code and docs would plausibly do it differently, and that would be wrong: what the user chose, an option tried and rejected (with the number that killed it), a constraint the code can't show. Most PRs add none. How something works goes in the docs or a comment beside the code; what changed goes in the PR and changelog.
- **One bullet, one to three lines**, under a topic heading (not a date): the choice, then why, then what it rules out. End it with `(Owner)` if the user chose it: only they change those. Anything else, change freely when you have a better reason.
- **It holds what is true now.** Edit or delete the entry a change overturns, in the same PR; don't append a correction. Past ~150 lines, cut what no longer passes the first test.
- Old files are dated logs. When you work in one, add to it by these rules, and grep it rather than reading it whole.

## 2. Inspect the repository and state

- Inspect branch, working tree, remotes, and recent history (`git status --short --branch`, `git log --oneline -5`). Learn the commit-subject style from history (e.g. `feat: …; release 1.5.0 (#33)`).
- Identify the base branch from the GitHub default branch; don't assume `main`.
- Preserve user changes; never include unrelated work.
- Check `gh auth status`. If access is missing, explain and continue locally.
- Check `git config user.email` before the first commit (workspace rule).
- Find how the project is built, tested, linted, formatted, versioned, and released (`.local-ci`, `scripts/`, `git tag`, `gh release list`).
- **CI is local, never GitHub Actions** (workspace rule): never add a `.github/workflows/` file or another service that bills for development. Checks live in an executable `.local-ci` at the repo root, run by `local-ci`, which posts a `local-ci` commit status to GitHub.
- **No `.local-ci`?** Add one (build, test, lint, format check for the project's toolchain, the same checks a CI would run; cheapest checks first so a failure shows in seconds, and independent halves such as Linux and Windows in parallel) as its **own PR first**, verify `local-ci` passes on that PR, and merge it per §0 before merging any feature PR. Feature work can proceed on its branch in the meantime.
- **Toolchains drift**: GitHub's runners always had the latest stable; this machine doesn't. When a lint or build fails here but not in another toolchain, compare versions first (`rustc --version`, `node --version`, against the one the error names) and update the toolchain (e.g. `rustup update`) before touching code.
- **Tests that change the machine** (installers, uninstallers, registry, services) never run on the user's real machine. Run them in a throwaway VM or container; when none is available, report those checks as not run, never as passed.

## 3. Branch and implement

- Branch from the updated base: `feat/<short-name>` or `fix/<short-name>`.
- Make the smallest coherent change that reads like the surrounding code (naming, comment density, idioms).
- Name the data shape first, then wire the feature fully: data model + persistence (with defaults and clamped/validated loading), UI/CLI controls, runtime logic, interactions with existing features.
- Extract decision logic into small pure functions so it can be unit-tested without the real environment (clocks, OS, hardware).

## 4. Validate — tests and live

- While you work, run the build and the tests for what you changed. The full suite, linter and formatter check run once, in `local-ci push` (§6): don't run them all by hand first, and don't re-run a check that passed on unchanged code. For a bug that's hard to reproduce or a risky change (a migration, data loss), check as much as you need. Fix what you caused. Never claim a check passed unless it completed.
- Add unit tests for the new logic, including edge cases and interactions with existing features. Assert literal expected values on observable behavior.
- **Verify live** when the change has user-visible behavior: run the real build, drive it (CLI flags, synthetic input), capture logs and screenshots, and look at them. Write small throwaway helpers (screenshot, input keep-alive, log watcher) in a scratch/tools directory when needed.
- Ask before disrupting something the user is actively running (stopping their app, replacing an installed copy) unless they asked you to install or test it. Back up user config before editing it for a test, and restore it afterwards.
- Report honestly what was verified live and what wasn't; record the latter in the QA doc (e.g. "⚠️ covered by unit tests, not observed live").

## 5. Keep the docs and version current — in the same PR

Every feature or fix PR is a release and updates, alongside the code:

- **Product spec** (e.g. `docs/PRODUCT.md`): behavior, defaults, ranges, interactions, limitations.
- **CHANGELOG.md**: a new version section (Keep a Changelog / SemVer) written for users.
- **Version bump** in the manifest (and refreshed lockfile): minor for features, patch for fixes. Major only when the user agrees to a breaking change.
- **QA / ROADMAP** docs where they exist.

PRs with no user-visible change (CI, refactors, internal docs) get no version bump or changelog entry and no release.

## 6. Commit, push, open the PR

- Stage only task files; review the staged diff.
- Commit subject in the repo's style; body explains what and why. Add any attribution lines the environment requires.
- Push with upstream through local-ci: `local-ci push -u origin <branch>`. It pushes, then runs the checks in the background (a systemd user unit, so it outlives your shell call) and posts the `local-ci` status, so every push gets checked. Never force-push routinely. Under autopilot (`CLAUDE_AUTOPILOT=1`) it queues the checks as an autopilot job instead and prints the job's ID: see **Unattended** in §7.
- `gh pr create` targeting the base branch. Description: **Summary** (what/why, as bullets), **Validation** (checks and results, live tests), **Choices** (only those §1 says to name), **Notes** (risks, limitations) — omit empty sections. Check for an existing PR first and update it instead of duplicating.
- One PR per reviewable step. Split when a PR mixes independent concerns (e.g. a refactor plus the feature that needs it: land the refactor first) or exceeds ~400 changed lines, not counting tests, docs, and lockfiles. Each split PR must build and pass on its own. Only the PR that completes the user-visible change bumps the version and releases.

## 7. Checks and merge

- `local-ci push` already started the checks; wait for them with `local-ci wait` (HEAD's status, bounded: exit 0 passed, 1 failed, 124 timed out). Never write your own wait loop: this machine's `gh` has no `pr checks --json`, `pgrep -f` matches the loop itself, and such loops have run for hours. If you pushed another way, run `local-ci` yourself, with the PR branch checked out and the tree clean. Don't edit or commit in that worktree while a run is going (use another worktree): a dirty tree makes the run refuse, and a new commit needs its own run.
- **Unattended (autopilot): never wait.** Once the PR is open with its checks queued as a job, park the rest in the night file (`handoff night`), one line naming the job ID: `- PR #12 (feat/x): job 2026-11-26-003-local-ci-ab12cd3; passed → merge and release (§7–8); failed → read its log, fix on the branch, push again (a new job) and park again`. Then end the task with the **handoff** skill (the next task, or none). Autopilot runs the job when the machine is free, and its next session takes the ready or failed line: it checks that the job's commit is still the PR's head, then merges or fixes, and removes the line.
- "Checks pass" means `local-ci` reports **success on the PR's current head commit**. A new push needs a new run (`local-ci push` starts it). Zero checks reported is **not** green: go back to the `.local-ci` step in §2.
- If checks fail because of your change, fix on the branch, push, and run again. The full log is in `~/.cache/local-ci/<owner>/<repo>/<sha>.log`.
- `local-ci` already retries a failure once. A success whose description starts `Flaky:` (also printed by `local-ci wait`, and in an autopilot job's result) passed only on the retry: you may merge, but name the flaky check in the PR and report it, or fix it in a separate `fix/` PR.
- If a failure looks unrelated (already red on the base branch), confirm it with `local-ci --dry-run` on the base branch. If it's still red and unrelated, open a separate `fix/` PR for it, merge that per §0, then rebase the feature branch and continue. Never skip, disable, or mark a test as flaky just to get green; if the fix isn't clear, report it and leave the feature PR open.
- If merge is allowed (§0): `gh pr merge <n> --squash --delete-branch` (or the repo's configured method). Otherwise stop here and report the ready PR. Never use admin bypasses or override required checks.
- **Stacked PRs:** before merging a PR that another PR is based on, retarget the stacked one to the base branch (`gh api -X PATCH repos/<o>/<r>/pulls/<n> -f base=main`; `gh pr edit --base` can fail here). `--delete-branch` on its base otherwise closes it.

## 8. Release and clean up

For a merged feature or fix PR, when release is allowed (§0):

- `git checkout <base> && git pull --ff-only`.
- If the repo has a release script (`scripts/release.sh`), run it from the updated base: it tags, builds the assets, and publishes the GitHub Release. Otherwise tag the merge commit with the bumped version (`git tag vX.Y.Z && git push origin vX.Y.Z`) and create the release with `gh release create vX.Y.Z` and the changelog section as notes.
- Deploys run locally too (e.g. `npm run deploy`), from the updated base, per the repo's `CLAUDE.md`.
- Confirm the release and its assets exist, and verify artifacts (checksums, `--version`) when installing or handing them off.
- Then delete the local copies of the released files (zips, installers in `dist/`): GitHub keeps them, and on this machine every build left behind eats disk (a full disk breaks builds and git). Packaging scripts should also remove the previous version's file when they write a new one.
- If the release fails, don't delete or move the tag silently; diagnose, fix forward with a patch release, and report.
- Don't remove worktrees or branches that hold user changes.

## 9. Report

Lead with the outcome: what shipped, version, PR link, merged/released state (or "ready PR, awaiting review" and why). Then how to use it (settings, defaults), validation results, and anything not verified live or left to do. Keep it short; details live in the repo docs. End with the **handoff** skill: a **Next session** block when a next task exists (unfinished work, or one the user asked for), or "No handoff: nothing left" (with the saved handoff deleted) when there is none. Never invent a next task to have something to hand off.
