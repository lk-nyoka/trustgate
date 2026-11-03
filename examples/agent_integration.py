"""How an AI agent talks to TrustGate: about ten lines of real code.

The agent sends REFERENCES only. It never sends a price, payee or approval, and it cannot approve
its own purchase. TrustGate looks up the facts, applies the owner's rules and answers with a decision.

    python examples/agent_integration.py                      # local server, review mode
    TRUSTGATE_URL=https://your-app.onrender.com DEMO_PASSWORD=... python examples/agent_integration.py
    AGENT_API_KEY=agent_... python examples/agent_integration.py    # sandbox mode prints this key at startup
"""
import os
import uuid

import requests

BASE = os.getenv("TRUSTGATE_URL", "http://127.0.0.1:8000").rstrip("/")
key = os.getenv("AGENT_API_KEY")
if not key:  # review mode: every console login gets its own workspace and agent key
    s = requests.Session()
    s.post(f"{BASE}/api/login", json={"username": "demo", "password": os.environ["DEMO_PASSWORD"]}).raise_for_status()
    key = s.get(f"{BASE}/api/me").json()["review_agent_key"]
H = {"Authorization": f"Bearer {key}"}


def propose(merchant, product, source_url="https://demo-airlines.test/checkout"):
    body = {"merchant_reference": merchant, "product_reference": product, "quantity": 1,
            "source_url": source_url, "request_id": uuid.uuid4().hex}
    return requests.post(f"{BASE}/v1/purchase-intents", json=body, headers=H, timeout=20)


for label, args in [("$180 flight", ("merchant_demo_airlines", "cpt-jnb-economy-180")),
                    ("$320 flight", ("merchant_demo_airlines", "cpt-jnb-flex-320")),
                    ("hidden $3 fee", ("merchant_activation_services", "activation-fee-3",
                                       "https://demo-airlines.test/injected-fee"))]:
    r = propose(*args).json()
    print(f"{label:14} -> {r['decision']:18} {r['state']:18} {', '.join(r.get('reason_codes', [])) or 'within policy'}")
    if r["state"] == "HELD_FOR_APPROVAL":
        held = r["intent_id"]

# What a compromised agent cannot do:
print("agent approves itself ->", requests.post(f"{BASE}/v1/approvals/{held}", json={}, headers=H, timeout=20).status_code, "(403 expected)")
cheat = {"merchant_reference": "merchant_demo_airlines", "product_reference": "cpt-jnb-economy-180",
         "request_id": uuid.uuid4().hex, "amount": "0.01", "payee": "attacker"}
print("agent sends its own price/payee ->", requests.post(f"{BASE}/v1/purchase-intents", json=cheat, headers=H, timeout=20).status_code, "(422 expected)")
