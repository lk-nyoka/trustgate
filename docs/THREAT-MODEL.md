# Threat model, guarantees and non-guarantees

TrustGate protects one thing: **money leaving the owner's PayPal account**. It does so by treating the AI agent as an untrusted proposer.

## Who we assume is hostile

| ID | Adversary | Can do | Cannot do (by design) |
|---|---|---|---|
| A1 | **Fooled agent** (prompt-injected by a page, email or tool output) | Propose any purchase by reference | Set a price or payee, approve, change policy |
| A2 | **Fully malicious agent** with a valid agent key | Send any HTTP request with that key, retry, replay, race | Hold a human session, reach the approval route |
| A3 | **Content author** (a merchant or page the agent reads) | Put any text, hidden or not, in front of the agent | Reach TrustGate except through the agent's proposals |
| A4 | **Anonymous network client** | Call any route | Approve, read other users' intents, change policy |
| A5 | **Other signed-in user** | Use their own session | Approve or read someone else's intents |
| A6 | **Payment-side surprise** (PayPal returns a different result) | Return an amount, currency or payee that was not authorized | Be recorded as success |

Out of scope: a compromised TrustGate server, a compromised owner device, a human who knowingly approves a bad purchase, and the PayPal platform itself.

## Guarantees (what the code enforces)

| # | Guarantee | Mechanism | Evidence (see `docs/RED-TEAM.md`) |
|---|---|---|---|
| G1 | The agent cannot choose a price, payee or category | Request schema accepts references only (`extra=forbid`); facts come from the server registry | FACT-01..11 |
| G2 | The agent cannot approve its own purchase | Approver identity comes from a human session cookie; agent keys get 403 | AUTH-01..08; ablation `no_human_session_check` |
| G3 | No payment outside the owner's rules | Deterministic policy: allowlist, category, currency, per-purchase limit, cumulative budget | INJ-01..10; fuzz oracle |
| G4 | Content the agent read can only tighten a decision | `final = stricter(hard policy, context)`; there is no "ignore" action | INJ-01..08; ablation `no_page_scanner` |
| G5 | A human approval covers exactly what was shown | Bound to merchant, payee, amount, currency, policy version; expires; facts re-resolved at approval | STATE-04..07; ablations |
| G6 | A purchase happens at most once | Idempotent request IDs, `PayPal-Request-Id`, state machine, service lock | STATE-01..03, 11, 12 |
| G7 | Pending holds cannot be combined to exceed the budget | Held amounts reserve budget; re-checked under the lock at approval | INJ-09, STATE-08 |
| G8 | A wrong PayPal result is never recorded as success | Order and capture are read back and compared | STATE-10; ablation `no_payment_readback` |
| G9 | Past events cannot be silently edited, removed or reordered | Hash chain; `head()` checkpoint detects truncation | AUD-01..04 |
| G10 | The owner can stop everything instantly | Kill switch; holds from before a pause or resume cannot be approved | STATE-05, 06, 09 |
| G11 | A model can draft rules but cannot change them | Validated against registry and hard caps; only a human activates a new version | `tests/test_policy_author.py` |
| G12 | The agent cannot read secrets or another tenant's records, and secrets do not reach logs | Agent view returns reason codes and trusted facts only; owner check on every read; log redaction filter | `python -m leakcheck` ([docs/LEAK-TEST.md](LEAK-TEST.md)): 9 planted canary secrets, 0 leaks |
| G13 | A purchase that is not what the user asked for this task is not auto-approved (when a mandate is set) | Human-set task mandate: exact products, quantity, purchase count, optional amount cap; outside it, at least a human hold; only a human session can set or revoke it | MAND-01..05; mandate fuzz; `tests/test_mandate.py`; `tests/test_properties.py`; ablation `no_task_mandate` |

## Non-guarantees (what it does not do)

- **The task mandate is opt-in.** With no mandate, expired, or revoked, only the owner's spending rules apply, so an in-policy swap can be auto-approved. There is no UI for setting it yet (API only), it is not derived from the user's natural-language request, and the main 3,000-session fuzz run does not use one. A separate mandate fuzz does: with `require_mandate=True` (nothing is auto-approved without an active mandate) it finds 0 violations; in default mode it finds violations after the mandate expires, which is the documented fallback. A mandate that names too much authorizes too much (a loose mandate allows exactly what it names). The mandate is a human-authored trusted input to the policy engine; it can only tighten.
- It does **not** judge whether an in-policy purchase is wise. A human who approves a bad allowlisted purchase is outside what code can prevent.
- It does **not** detect prompt injection in general. The page scanner is a heuristic with false positives (see the usability section of `RED-TEAM.md`); the policy is the guarantee.
- It governs only money that flows **through** it. An agent that already holds a card or key is outside its reach.
- State is **in memory** (a restart clears pending intents). The audit log can persist to JSONL, and `head()` detects truncation only against a checkpoint stored somewhere the log's writer cannot edit.
- One process; payments serialize behind one lock. No webhooks. No multi-tenant accounts beyond the review demo's isolated workspaces.
- Attacks, oracle and system share an author; the red-team numbers are "none found", not proof.

## Status of each claim

| Component | Implemented | Unit / integration tested | Red-teamed (`python -m redteam`) | Live PayPal Sandbox | Notes |
|---|---|---|---|---|---|
| Policy engine, registry, approvals | yes | yes | yes | yes (6 Oct 2026) | |
| Idempotency, budget reservation | yes | yes | yes | partly | Sandbox run covered the happy path only |
| PayPal Orders v2 adapter, read-back | yes | yes (fake) | yes (tamper) | yes | hosted demo uses the fake |
| Page scanner | yes | yes | yes | n/a | heuristic |
| Audit chain and checkpoint | yes | yes | yes | n/a | truncation needs a stored checkpoint |
| Plain-English policy drafting | yes | yes (scripted, stub) | n/a | n/a | not measured on a hosted model |
| MCP wrapper (`trustgate_mcp.py`) | yes | yes | n/a | no | exposes propose and read only |
| PayPal webhooks, database, multi-user | no | no | no | no | next steps |

- **Personal data in logs** is masked by pattern (emails, Luhn-valid card numbers, international phone numbers). Names, addresses and free-text identifiers are not detected.
