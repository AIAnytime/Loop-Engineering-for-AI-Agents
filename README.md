# Loop Engineering for AI Agents

An agent that runs once is a demo. An agent that runs every morning, finds its own work, is
refused by its guardrails, is overruled by its tests, and knows when to wake a human — that
is a system.

This repo is a small, complete, **working** example of the second thing.

> "You shouldn't be prompting coding agents anymore. You should be designing loops that
> prompt your agents." — [@steipete](https://x.com/steipete)

The whole thesis is that **the engineered artifact is not the prompt — it is
[`loop.yaml`](loop.yaml)**. Read that file first. Note the ordering: stop conditions come
before everything else, because the first thing you decide about a loop is not how it starts,
but how it stops.

---

## What it does

It repairs a deliberately broken Python repo (`orderkit`), which the loop seeds for itself:

1. **DISCOVERY** — runs pytest, finds 13 failures, groups them into ~5 root-cause findings. Nobody hands it a ticket.
2. **HANDOFF** — each finding gets its own git worktree and branch, so parallel work can't collide.
3. **GENERATION** — the fixer model gets tools and a worktree, and permission to be wrong.
4. **VERIFICATION** — pytest (scoped to the finding, diffed against a baseline), then a **skeptic that is a different model** and never sees the fixer's reasoning.
5. **PERSISTENCE** — verdicts, attempts and escalations are written to disk. The agent forgets; the repo doesn't.

It stops on its own, and it commits to a branch — it never merges. A human runs `merge`.

## The four layers

| Layer | Unit of work | In this repo |
|---|---|---|
| Prompt | one instruction | `loopengine/skills/*.md` |
| Context | one window | `loopengine/agents.py` |
| Harness | one bounded execution | `loopengine/harness.py` |
| **Loop** | **many executions, over time** | **`loopengine/graph.py` + `loop.yaml`** |

Drop one of the five moves and the loop fails in a way that has a name — the *nodding* loop
(no verification), the *amnesiac* loop (no persistence), the *tangled* loop (no handoff), the
*blind* loop (no discovery), the *manual* loop (no schedule).

---

## Run it

```bash
pip install -r requirements.txt
echo "OPENAI_API_KEY=sk-..." > .env

# seed a broken repo and let the loop repair it   (~2 min, a few cents)
python -m loopengine.cli run --fresh

# what the loop refused to decide, waiting for a person
python -m loopengine.cli inbox

# the human gate: read the diffs, then open the door
python -m loopengine.cli merge

# the heartbeat — a loop that only runs when you run it is not a loop
python -m loopengine.cli heartbeat --interval 300
```

Model names and per-token pricing live in `loop.yaml`. **Change them to models your account
can actually call** — the budget stop condition is computed from that pricing table.

---

## Guardrails are code, not instructions

Two paths are denied. They are denied for completely different reasons:

- **`orderkit/billing/**`** — blast radius. Real money. A human decides.
- **`tests/**`** — these are the grader. *An agent that can edit its own grader has no grader.*

A protected finding is routed to a human **before a single token is spent on it**. The loop
does not dispatch an agent, watch it get refused, and call that a guardrail. It writes a note
in `.loop/inbox/` explaining what it could not decide, and what your options are.

And when the mechanical gate and the reviewer model disagree, the machine wins:

```python
# agents.py — the model does not get a vote it can be flattered out of
if not gate.passed and verdict["verdict"] == "approve":
    verdict["verdict"] = "reject"
    verdict["reasons"].insert(0, f"OVERRIDDEN BY MECHANICAL GATE: {gate.reason}")
```

---

## The experiment

`experiment.py` runs two arms that are identical except for **who is allowed to say "done"**:

- **A. GATED** — pytest + a skeptical review by a different model.
- **B. NODDING** — no test gate. The model that wrote the code is asked if the code is good,
  and the loop believes it.

Same generator (deliberately turned down to a small model), same repo, same guardrails.
Ground truth is computed afterwards by pytest — never by asking a model how it thinks it did.

```bash
python experiment.py --trials 3 --fixer gpt-5.4-nano
```

### The honest result

**The result I expected did not happen.** The script was written to deliver the punchline
*"the nodding loop shipped N broken fixes"*, and across 3 trials per arm, **N came out zero**.
Reporting it any other way would be exactly the sin this loop is built to prevent.

| 3 trials per arm | A. Gated | B. Nodding |
|---|---:|---:|
| Fixes approved by the loop | 15 | 11 |
| …actually green under pytest | 15 | 11 |
| …actually broken, and shipped | **0** | **0** |
| Correct fixes thrown away | 1 | **4** |
| Escalated to a human | 4 | 6 |
| Total cost | $0.1116 | $0.0563 |

What happened instead is more interesting. The self-reviewer was not sycophantic — it was
**incoherent**. It rejected its own *correct* pricing fix three times in a row and escalated
it to a human, because it kept seeing unrelated tests failing elsewhere in the suite and read
them as evidence that its own change was incomplete. It never ran those tests. It was
*recalling* them.

So the claim the data supports is narrower than the one I set out to prove, and still worth
the money: **the gate converts a model's vague anxiety into a scoped, machine-checked answer**,
and recovers the real work a self-grading loop throws in the bin. Four good fixes discarded
versus one, for five cents.

Be suspicious of that table, including where it flatters the gate. Three trials is a small
number, the seeded bugs are single-file and easy, and "ships a regression" is a tail event
that three trials will not reliably sample.

The gated arm's zero, though, is not luck and does not need a bigger sample. When the gate is
red, approval is unreachable *in code*. That is the difference between a low failure rate and
a structural guarantee — and it is the entire argument for building loops this way.

---

## Layout

```
loop.yaml              the artifact you actually engineer — read this first
experiment.py          gated vs nodding, ground truth by pytest
loopengine/
  graph.py             THE LOOP — five moves, and the stop conditions
  guardrails.py        deterministic Python. No LLM in the decision path
  agents.py            triager / fixer / skeptic / goal-checker
  harness.py           one agent, one toolbelt, one bounded run
  memory.py            "the agent forgets. the repo doesn't."
  tools.py             real subprocesses, real git worktrees, real pytest
  trace.py             every token, every dollar, every refusal
  skills/              frozen role instructions, one per agent
  sandbox_seed.py      seeds a real repo with real bugs (incl. a regression trap)
results/               experiment output, computed by pytest after the fact
```

## License

Proprietary — all rights reserved. This code is published for viewing and evaluation only; no use, copying, modification, redistribution, commercial use, or use as AI/ML training data without written permission. See [LICENSE](LICENSE). Commercial licensing: aianytime07@gmail.com · sonu@aianytime.net.
