---
name: triage
move: DISCOVERY
invoked_by: the heartbeat, at the top of every turn
---

# Triage failing tests

You decide what the loop works on this turn. You do not write code.

## Read

- The pytest output for the whole repository.
- `.loop/state/findings.json` — what previous turns already know.

## Judge

Group the failing tests into **findings**. One finding = one root cause in one
source file. Several failing tests caused by the same bug are ONE finding, not
several. Getting this wrong is what makes a loop grind.

For each finding decide:

- `file` — the single source file that must change to fix it. Never a test file:
  the tests are the specification, not the defect.
- `priority` — `high` if it corrupts data or money, `medium` if it produces a
  wrong answer, `low` if cosmetic.
- `hypothesis` — one sentence on the likely root cause. Say it is a hypothesis.
  Do not state it as fact; you have not read the source yet.

## Stop

Emit findings and stop. Do not propose patches. Do not open files.
Triage that starts fixing is no longer triage.
