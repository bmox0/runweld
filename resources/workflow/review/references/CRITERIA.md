# Review criteria

What counts as a finding. The reviewer reads this file, and nothing else
defines it.

## The producible-source rule

**A finding cites its source**, or it is not written down. A source is one of:

- the plan or its epic: the Result, a decision in the Approach, Out of scope,
  a phase, a Done use case;
- a written project rule: AGENTS.md, the project's style skills,
  CONTRIBUTING, an ADR, CONTEXT.md for names;
- a check that fails, or a behaviour you can show: the input, the path through
  the code, the wrong result;
- a smell from the list below.

> "I don't like this name" does not pass.
> "AGENTS.md puts handlers of this kind in `hooks/`; this one is inside the
> component" passes.

A pattern that merely exists in the code is not a rule. What you saw goes under
Observations.

## Defects

Correctness, behaviour, security, data integrity, a Done use case the code
cannot reach, a test that cannot fail, and any product rule in `docs/spec/`
that the code breaks, its source the rule's ID (`area#rule`;
[FORMAT.md](../../spec/references/FORMAT.md)). A rule explicitly changed or
removed by `<task>/spec.md` is judged by the approved delta. Show each one:
inspect the code and evidence, and give the input and the result.

A test that cannot fail passes with the behaviour it names broken. It asserts on
a mock rather than on behaviour, computes its expectation with the code under
test, or fails only on a crash or a missing selector. A use case the plan
declared with no test and no path to it is a Defect too.

## Conventions

A cited departure from a written project rule. Conventions block Judge `pass`
and enter the fix loop like Defects.

Blocking test Conventions (source: `runweld help guide tdd`):

- Missing `area#rule` ID on a test for a spec-cited Done item.
- Implementation-coupled test widening private visibility, asserting internal
  call graphs, or checking language/type guarantees so refactors break it.

## Observations

True and worth knowing, never counted or blocking: outside the range, unnamed
smells, design worries, or risks for a later plan.

## The smells

Fowler's (*Refactoring*, ch. 3). Judgement calls, never automatic violations;
project rules override them and tool-enforced items are skipped. A smell is a
Convention only when a project rule names it; otherwise an Observation.

- **Mysterious Name** — a name that does not say what it does or holds.
- **Primitive Obsession** — a primitive standing in for a domain concept.
- **Data Clumps** — the same few fields keep travelling together.
- **Feature Envy** — a method reaching into another object's data more than its own.
- **Repeated Switches** — the same cascade on the same type recurs.
- **Message Chains** — a long `a.b().c().d()` the caller should not depend on.
- **Middle Man** — a unit that mostly delegates onward.
- **Refused Bequest** — a subclass ignoring most of what it inherits.
- **Speculative Generality** — abstraction for a need the plan does not have.
- **Duplicated Code** — the same logic shape in more than one place.
- **Shotgun Surgery** — one logical change forcing scattered edits.
- **Divergent Change** — one module edited for several unrelated reasons.

## Never a finding

- A different order of work, or a different split into commits.
- Anything the plan or the epic decided. A decision that looks wrong goes to
  the human as a question, not into the lists.
- A finding an earlier pass closed.
- Formatting a tool enforces.
- The author's stated rationale. Judge the code.
