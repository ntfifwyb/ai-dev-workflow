---
name: engineering-principles
description: Core engineering principles for writing, debugging, testing, and verifying code — smallest change, data shape first, guards at boundaries, low reader load, root-cause fixes, behavior-level tests, proof against the real artifact, explained numbers, idempotent operations, lessons encoded in structure. Use before designing or implementing non-trivial code, when debugging, when writing or reviewing tests, when reporting a measurement, and before declaring work done.
---

# Engineering Principles

Apply the ones that fit the task. When a principle changes a decision, say which one and what it changed in your report. Repository guidance (`CLAUDE.md`, `AGENTS.md`) wins over these.

## Design

**1. Smallest change; subtract before you add.** Look for deletions before additions. Remove dead code, redundant guards, and one-caller wrappers first, then build on the simpler base. No speculative validators or options beyond what the task needs. If a new signal has to be threaded through many layers, look for a more direct path.

**2. Data shape first.** Name the core types and data structures before writing logic, and trace how they're read. Encode the domain in a structure (state machine, enum/discriminated union, lookup table, typed model) instead of scattered booleans and growing if/else chains. A second boolean that must stay in sync with the first is the sign you skipped this. Don't force an abstraction when the current shape is already clear and local.

**3. Guards at boundaries, trust inside.** Validate and parse at system boundaries (CLI args, config, files, network, external APIs) into typed domain values. Inside, trust the types: no re-validation, no defensive nil checks deep in call chains. Keep decision logic in pure functions the thin shell calls.

**4. Minimize reader load.** Count the layers between a question and its answer, and the mutable state a reader must hold. Inline pass-through layers and single-implementation adapters. Prefer returns over mutations, locals over fields, derived values over synced copies. Test: can a new reader answer "where does X come from, and what can change it?" in 30 seconds?

**5. Idempotent operations.** Anything that mutates state (installers, migrations, setup scripts, sync loops) must converge to the same end state when run twice or after crashing halfway. If the outcome "depends on what was left behind", add a reconciliation step.

## Debugging

**6. Fix root causes.** Reproduce first. Ask "why" until you reach the cause, and fix it there. A guard that silences a crash is a symptom fix. When stuck, instrument and read the real error instead of guessing. Grep for the same pattern and fix every instance. For "broken after restart" bugs, suspect stale persistent state (config, cache, lock files) before code.

**7. Attack the premise.** When two fixes resting on the same assumption have both failed, stop fixing. Write the shared assumption down as one sentence and test it directly before trying a third fix.

## Verification

**8. Test behavior, not implementation.** Call the code the way its users do and assert a literal expected value: `assert_eq!(slugify("Hello, World!"), "hello-world")`. Before keeping a test, ask: would it still pass if every function it calls returned nothing/default? If yes, it can't catch a defect — rewrite the assertion or delete it. Watch for: only `is_some`/`toBeDefined`-style asserts, only "mock was called", expected values computed by the code under test, and tests that restate a constant.

**9. Prove it works on the real artifact.** Before declaring done, check the real thing: run the binary, read the actual value, look at the screenshot, inspect the diff. "It compiles", a passing proxy, or a subagent's self-report is not proof. Prefer a rerunnable script over a one-time eyeball. If a check fails, suspect the observation method before the system. Say plainly what you verified and what you didn't.

**10. Explain the number.** Before reporting a speedup, regression, or any measured figure: name what limits it ("why not twice as good?"), rule out errors, cached or skipped work, and noise, and report the run count and spread with it.

## Meta

**11. Encode lessons in structure.** When the same correction comes up twice, turn it into a mechanism — a type that makes the bad state unrepresentable, a lint or CI check, a test, a script — instead of another written instruction. Prefer the strongest mechanism available.

---

Adapted from the principles in [pstack](https://github.com/cursor/plugins/tree/main/pstack) by Lauren Tan (MIT). See `NOTICE.md`.
