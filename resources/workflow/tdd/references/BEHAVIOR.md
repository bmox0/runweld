# Testing behaviour, not implementation

A test earns its keep when it catches broken contracts and stays green across
internal refactors. Use these contrast pairs when deciding what to assert.

## 1. Public contract vs. private internals and call graphs

**Bad** — exposes private helpers for testing and asserts internal call order:

```text
// Bad: widening visibility and spying on internal collaborators
export function _roundCents(n) { ... }       // made public only for tests
test("calculateTotal rounds", () => {
  const spy = spyOn(pricing, "_roundCents")
  calculateTotal(items, "SAVE10")
  expect(spy).toHaveBeenCalledTimes(1)
})
```

Why this fails: replacing manual math with a library or renaming `_roundCents`
breaks the test even when every total is right, while a wrong discount formula
still passes.

**Good** — exercises the public seam with hand-derived expectations:

```text
test("calculateTotal applies percentage coupon and rounds half-up", () => {
  expect(calculateTotal([{ price: 10.05 }], "SAVE10")).toBe(9.05)
  expect(() => calculateTotal([{ price: 10 }], "EXPIRED")).toThrow(/expired/i)
})
```

## 2. Observable edge effects vs. language or layout checks

**Bad** — asserts private fields or language/type guarantees:

```text
test("client retries", () => {
  const client = new ApiClient(fakeFetch)
  expect(Object.hasOwn(client, "maxRetries")).toBe(true)
  expect(typeof client.fetchWithRetry).toBe("function")
})
```

Why this fails: it checks language semantics and field layout rather than retry
behaviour, firing on refactors and passing even if retries never run.

**Good** — stubs only the external network edge and asserts the observable outcome:

```text
test("fetchWithRetry succeeds on third attempt after two transient 503s", async () => {
  const transport = fakeTransport([503, 503, { status: 200, body: "ok" }])
  const res = await new ApiClient(transport).get("/health")
  expect(res.body).toBe("ok")
})
```
