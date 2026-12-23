# Review criteria

What counts as a finding. The reviewer reads this file; nothing else defines it.

## Scope & complete single pass

- **Full:** cross-check the full diff against `plan.md` (`## Done`) and `<task>/spec.md`
  delta in one pass. Never audit unrelated files or untouched `docs/spec/`. Do not
  stop after the first finding — report all independent findings together, deduplicated,
  with `where`, impact, `source`, reproduction details, and `again` on repeats. Mark
  runtime/E2E/UI/manual checks `deferred_to_verifier` or `deferred_to_human` (never `verified`).
- **Delta:** inspect only the delta diff, addressed items/notes, and touched open gaps.

## The producible-source rule

**A finding cites its source**, or it is not written down:

- plan/epic: Result, Approach decisions, Out of scope, phase, Done case;
- written rule: AGENTS.md, style skills, CONTRIBUTING, ADR, CONTEXT.md;
- failing check or reproducible behaviour (input, path, wrong result);
- a smell listed below.

> "I don't like this name" fails.
> "AGENTS.md puts these handlers in `hooks/`; this one is inside the component" passes.

Existing code patterns alone are Observations, not rules.

## Defects

Correctness, behaviour, security, data integrity, absent planned items (`missing`
coverage + `defect`), unreachable Done cases, tests that cannot fail, and `docs/spec/`
rules broken by the diff (`area#rule`; [FORMAT.md](../../spec/references/FORMAT.md);
`<task>/spec.md` delta governs changed/removed rules). Show code evidence, input, and wrong result.

A tautological test passes when the behaviour breaks (asserts on a mock, computes
its expectation via the code under test, or fails only on crash/missing selector).
A planned Done case with no test and no path is a Defect.

## Conventions

Cited departure from a written rule; blocks Judge `pass` like Defects.

Blocking test Conventions (`runweld help guide tdd`):

- Missing `area#rule` ID on a test for a spec-cited Done item.
- Implementation-coupled test widening private visibility, asserting internal call graphs, or checking static types so refactors break it.

## Severity tiers

Assign every finding a `severity` alongside its `kind` (defaults: `defect`/`convention` -> `major`, `observation` -> `improvement`, `unjudged` -> `minor`):

- **`critical`** — data loss, secret leak, security or corruption risk. Always blocks, even on rare paths.
- **`major`** — broken required behavior, spec rule violation, or primary scenario. Always blocks.
- **`minor`** — non-critical issue; requires explicit fix or owner/judge deferral with recorded risk (never silently dropped).
- **`improvement`** — out-of-scope suggestion or polish; never opens Fix on its own.

Never downgrade a mandatory failure (failed required check, missing required Done item, or broken spec rule) to `minor` or `improvement`.

## Observations

True and worth knowing, never blocking: outside range, unnamed smells, design worries, or future risks.

## The smells

Fowler (*Refactoring*, ch. 3). Judgement calls; project rules override and tool-enforced items are skipped. A smell is a Convention only if a project rule names it; otherwise an Observation.

- **Mysterious Name** — unclear what it does or holds.
- **Primitive Obsession** — primitive standing in for a domain concept.
- **Data Clumps** — same fields travelling together.
- **Feature Envy** — reaches into another object's data more than its own.
- **Repeated Switches** — same type cascade recurs.
- **Message Chains** — long `a.b().c().d()` coupling.
- **Middle Man** — unit mostly delegating onward.
- **Refused Bequest** — subclass ignoring most inherited members.
- **Speculative Generality** — abstraction for an unplanned need.
- **Duplicated Code** — same logic shape repeated.
- **Shotgun Surgery** — one logical change forcing scattered edits.
- **Divergent Change** — one module edited for unrelated reasons.

## Never a finding

- Different work order or commit split.
- Plan or epic decisions (raise concerns as human questions).
- Findings closed earlier.
- Tool-enforced formatting.
- Author's rationale (judge the code).
