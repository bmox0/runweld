---
name: tdd
description: "Red before green: one failing test at the seam where the behaviour is observable, then the simplest code that passes. Read by the implementer."
---

# Red before green

Find the public seam where behaviour is observable, and write tests there in the
project's style.

## The cycle

1. **Red.** One test, one behaviour, named for what should happen. Run it and
   watch it fail because the behaviour is missing, not from a crash or setup
   error. A test that passes immediately or was never watched fail proves
   nothing.
2. **Green.** Simplest code that passes; nothing extra.
3. **Green everywhere.** All neighbouring tests pass with clean output. Tidy
   names and duplication only while green.

Delete production code written before its test and rewrite it from the test.

## Keeping a test honest

- **Survive internal refactoring.** Rewriting internals behind the same public
  contract leaves every test green without edits.
- **Test the public contract, not private internals.** Never export or widen
  visibility of private helpers or fields just to test them. Extract complex
  internal logic into a cohesive module with its own contract.
- **Mock only external edges.** Stub network, filesystem, external CLIs, or
  clocks — never internal collaborators. Assert returned values or observable
  state, not internal call graphs.
- **Skip language and type guarantees.** Do not test property existence, static
  types, or module exports.
- **Derive expectations by hand.** Values computed by the code under test pass
  regardless.
- **Carry the rule's ID.** Tests for a spec-cited Done item include `area#rule`
  in their name or title.
- **A test failing only on crash or missing selector is a Defect.**

See [BEHAVIOR.md](references/BEHAVIOR.md) for concrete good vs. bad pairs.
