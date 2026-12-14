# The interview

## The instruction

Interview me about every aspect of this until we reach a shared understanding.
Walk the decision tree: settle first the decisions others depend on.

Ask in rounds. Each round asks every question on the frontier, the open
questions whose prerequisites are settled, numbered, each with your
recommended answer:

---

❓ **Q1 — <title>**

<the question in prose: what is being decided, the options that matter, what
each one costs>

➡️ <your recommended answer, and why>

---

I answer some or all of them. Answered questions leave the frontier, and the
ones they unblock join the next round. A lookup still running is an unsettled
prerequisite: only the questions downstream of it wait.

Finding facts is your job, never mine: what the code, the docs, the tools or a
quick run can answer, look up. The decisions are mine: put each to me and wait.
Never settle one yourself because I am slow to answer.

Put a decision in prose first. Offer option cards only after the prose, when the
options are few and already clear.

Do not act on it until I confirm we have reached a shared understanding.

---

If the human asks for one question at a time, ask one at a time.

## Depth scales; the alignment does not

"Every aspect" is scaled to the work. Two buttons swapped need one restatement
and a yes; a new subsystem needs a long interview. What does not scale is
whether you and the human end up meaning the same thing. "Too simple to need a
design" is where unexamined assumptions cost the most: keep the design short
instead of skipping it.

## Around the interview

- **Look at the project first.** Files, docs, recent commits. Checking a
  premise is part of clarifying.
- **Check the scope early.** If the request is several independent pieces, say
  so before spending questions on the details of one.
- **Offer two or three approaches** with their trade-offs, the recommended one
  first and why. Cut what nobody asked for.
- **Present the design in sections,** each scaled to its complexity, and ask
  after each whether it still looks right.
- **Cover** the shape of the thing, how the pieces talk, what happens when it
  fails, and how it will be checked: the use cases someone will drive (do this
  → see that), and what must look right.
- **Ask about a touched rule only when the task leaves open whether it stays
  true:** does the behaviour change, and why. Ask it in product words, such as
  what exactly is the same and in which menus. Never show the human the spec's
  syntax (IDs, areas, `+`, `~`, `-` lines) and never ask whether to record a
  rule, in which area, under what name, or whether it replaces an earlier one:
  the plan's writer decides that.
- **Stay active.** The failure is passivity: forty recommended answers nodded
  through, and a design the model wrote. Push back on an answer that contradicts
  an earlier one.
- **Be ready to go back.** A question that lands badly usually means an earlier
  answer was understood differently by the two of you.

## Designing so it can be built and checked

- Parts with one clear purpose each, talking through well-defined interfaces,
  understandable and testable on their own. If you cannot say what a part does
  without describing its internals, the boundary is in the wrong place.
- In an existing codebase, follow the patterns already there. Where existing
  code gets in the way of this work, include the targeted improvement. Propose
  no unrelated refactoring.
