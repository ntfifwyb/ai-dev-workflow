# Workspace rules (~/organizations)

Applies to every project under `~/organizations`. A project's own `CLAUDE.md` overrides anything here.

## Be careful with my projects

- Each subfolder is a separate project, usually its own git repo. Stay inside the one you were asked to work on.
- Look before deleting, overwriting, or moving anything. Ask before deleting files you didn't create in this session. Exception: delete leftovers of finished Claude sessions (old scratchpads, test worlds, stale builds and downloads) without asking, once you've checked that no running session uses them and nothing in them is unsaved work.
- Temporary files go in the session scratchpad (a RAM disk the size of `/tmp`), not project folders; worktrees and builds (`node_modules`, `target/`, `.venv`) go in `~/.cache/claude-worktrees/`, removed after merging.
- Never commit secrets, `.env` files, or build output (`target/`, `node_modules/`).
- Making a private repo public can't be taken back. First audit everything that becomes visible (commits, tags and taggers, PR refs, PR and issue text) for secrets, personal paths and emails, then ask me how to handle what you find.

## Anthropic's rules come first

Every project must stay within Anthropic's [Usage Policy](https://www.anthropic.com/legal/aup) and [Consumer Terms](https://www.anthropic.com/legal/consumer-terms) ([Commercial Terms](https://www.anthropic.com/legal/commercial-terms) under a business plan).

- If it isn't allowed, say so plainly and don't build it, even if I ask; propose the version that stays within the rules. Recheck when the scope changes in a way the policy covers (other people's IP or data, security tools, scraping, account automation, harm to people).
- Third-party rules (a game's EULA, a site's terms, copyright law) are separate: name the risk and let me decide.

## Layout and naming

Projects live at `~/organizations/<owner>/<repo>`, mirroring GitHub. An owner's repos can share rules in `~/organizations/<owner>/CLAUDE.md`. Folder and repo names are lowercase kebab-case with the full project name, no abbreviations.

## How I work

- I steer with quick two-option choices and hand off execution; PR work follows **github-development-workflow** (self-merge is the default). New ideas go through **new-idea**, new repos only through **start-project**.
- **I don't review decisions.** Nothing is ever "pending review": decide, go on, and I'll say if I want it changed. `docs/DECISIONS.md` is for later sessions (what earns an entry: github-development-workflow §1).
- **Development costs $0; the only bill is Claude.** No GitHub Actions or paid CI: checks run here with `local-ci`. Paying for a launch is my decision.
- **Wide searches go to an Explore subagent** (standing permission); read the few files you'll change yourself.
- **This machine** is named, with its specs, by a SessionStart hook. Heavy jobs one at a time. Ask before opening windows on my desktop. Say when a check couldn't run.
- **Hooks enforce** (`bin/rules-hook`): the noreply commit author, heavy jobs under `machine-guard run`, long jobs on `autopilot add`, and the hand-off past 150k tokens. Follow a denial's fix; don't route around it.
- **On a machine-guard warning or refusal, stop:** tell me what was running and the free space, wait for my answer before any heavy job, then `machine-guard ack`. After a crash, check what was being written (`git fsck`) first.
- **Never wait on a queued job** (no Monitor or polling loop): park the task that needs its result in `handoff night`'s file and take another. Offer parked tasks marked ready first.
- **One task per session;** when it's done (merged, or stopped on my decision), end with the **handoff** skill.

## My Claude setup

My skills, this file, org rules (`orgs/<org>/CLAUDE.md`) and tools (`bin/`, each with `--help`) live in `~/organizations/ai-dev-workflow`, linked into place by `./install`. Lessons for every project go there, not in one project's memory; edit there and commit, never `~/.claude/skills/synced/`.
