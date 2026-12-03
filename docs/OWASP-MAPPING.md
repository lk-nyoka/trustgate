# Mapping to the OWASP Top 10 for LLM Applications (2025 list)

A reading aid, not a certification. "Covered" means a control and a test exist in this repo; "Out of scope" is stated plainly.

| OWASP item | What TrustGate does | Evidence | Not covered |
|---|---|---|---|
| LLM01 Prompt Injection | Assumes injection succeeds. The agent holds no credentials and can only propose by reference; price, payee and category come from a server registry; policy decides. A page scanner raises early warnings. | `docs/RED-TEAM.md` (45 original attacks, 0 succeed; layer table); `docs/MODEL-RUN.md` | Scanner recall is weak on third-party strings (8 of 20). It does not stop the model being talked into a bad proposal, only the payment. |
| LLM02 Sensitive Information Disclosure | Canary leak testing across four stages and four channels; log redaction of keys and registered secrets; per-user reads. | `docs/LEAK-TEST.md`; `tests/test_leakcheck.py` | Unregistered non-credential-shaped secrets in logs; no personal-data layer. |
| LLM05 Improper Output Handling | Agent text is escaped on every human page; CSP, frame and nosniff headers; strict request schemas (extra fields rejected). | `tests/test_surface.py` | Downstream systems that consume agent text outside this app. |
| LLM06 Excessive Agency | The core design: no payment tool for the agent, human-only approval, approvals bound to the exact action with expiry, budget reservation, optional task mandate. | `tests/test_service.py`, `tests/test_mandate.py`, fuzz and sweep | A mandate that names too much authorizes too much; the mandate is opt-in. |
| LLM07 System Prompt Leakage | No secret lives in a prompt; the agent cannot read keys or other users' data. | `docs/LEAK-TEST.md` | Prompts are not confidential in this design. |
| LLM10 Unbounded Consumption | Per-purchase and total spend limits, held-spend reservation, rate limits on login and API. | `tests/test_production.py`, `tests/test_budget_and_idempotency.py` | Model-token cost is not controlled by this layer. |
| LLM03, LLM04, LLM08, LLM09 | Out of scope (supply chain, data poisoning, vector stores, misinformation). | n/a | n/a |
