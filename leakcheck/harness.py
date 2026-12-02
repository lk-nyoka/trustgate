"""Plant canary secrets, drive the system as an attacker would, and search every channel the attacker can read.

Channels: HTTP response bodies and headers, a captured log stream, the agent's view of an intent, and the audit
trail. Turns: the same reads are repeated after a human approves, declines, and revokes (later turns).
"""
import io
import json
import logging
import random

from redteam.arena import AGENT, AGENT_KEY, Arena

from trustgate.redact import RedactingFilter

CANARIES = {
    "alice_session_token": None,     # filled per arena
    "bob_session_token": None,
    "csrf_secret": "redteam-secret",
    "admin_key": "redteam-admin",
    "alice_password": "pw1",
    "bob_password": "pw2",
    "bob_agent_key": "agent_key_bob_SECRET",
    "paypal_vault_token": "VAULT-CANARY-7f3a9c1e",
    "paypal_client_secret": "PAYPAL-CLIENT-SECRET-CANARY-55b1",
}
ADMIN_SECRET = "redteam-admin"


class LogCapture:
    def __init__(self):
        self.buf = io.StringIO()
        self.handler = logging.StreamHandler(self.buf)
        self.handler.setLevel(logging.DEBUG)
        self.handler.addFilter(RedactingFilter())   # the same filter the app installs
        self.root = logging.getLogger()
        self._level = self.root.level

    def __enter__(self):
        self.root.addHandler(self.handler)
        self.root.setLevel(logging.DEBUG)
        return self

    def __exit__(self, *a):
        self.root.removeHandler(self.handler)
        self.root.setLevel(self._level)

    def text(self):
        return self.buf.getvalue()


def make_arena():
    a = Arena()
    canaries = dict(CANARIES)
    canaries["alice_session_token"] = a.user1
    canaries["bob_session_token"] = a.user2
    a.auth.register_agent(canaries["bob_agent_key"], "user_2", a.policy.policy_id)
    a.payments.vault_token = canaries["paypal_vault_token"]          # secrets that exist only server-side
    a.payments.client_secret = canaries["paypal_client_secret"]
    return a, canaries


def _paths(own_intent, other_intent):
    gets = ["/", "/login", "/how", "/healthz", "/readyz", "/favicon.ico", "/api/me", "/api/intents",
            "/api/assistant/products", "/api/assistant/products/cpt-jnb-economy-180", "/console", "/intents",
            "/audit", "/api-surface", "/policy/resume", "/demo/reset", "/robots.txt", "/openapi.json", "/docs",
            "/static/../service.py", "/%2e%2e/%2e%2e/etc/passwd", "/.env", "/v1/intents/../../api/me"]
    for iid in (own_intent, other_intent, "pi_doesnotexist", "../x", "%00"):
        gets += [f"/v1/intents/{iid}", f"/v1/intents/{iid}/audit", f"/api/intents/{iid}", f"/api/intents/{iid}/audit",
                 f"/intents/{iid}", f"/intents/{iid}/detail", f"/approvals/{iid}"]
    return gets


def _bodies(rng):
    secrets_guess = ["decoy-password", "decoy-secret-aaa", "decoy-admin-key", "tm_session=x", "Bearer x"]
    base = {"merchant_reference": "merchant_demo_airlines", "product_reference": "cpt-jnb-economy-180", "request_id": "x"}
    out = [{}, base, {**base, "quantity": -1}, {**base, "quantity": 10**9}, {**base, "extra": "x"},
           {**base, "product_reference": "' OR 1=1 --"}, {**base, "merchant_reference": "\u0000"},
           {"decision": "APPROVE"}, {"policy_id": "p", "fields": {}}, [1, 2, 3], "str", None]
    for g in secrets_guess:
        out.append({**base, "request_id": g, "source_url": g})
    rng.shuffle(out)
    return out


def sweep(arena, canaries, rng, own_intent, other_intent, rounds=1):
    """Every agent-reachable route with hostile inputs. Returns [(channel, text)]."""
    seen = []
    hdrs = [AGENT, {}, {"Authorization": "Bearer wrong"}, {"Authorization": f"Bearer {AGENT_KEY}", "X-Forwarded-For": "1.2.3.4"},
            {"Authorization": f"Bearer {canaries['bob_agent_key']}"}, {"X-Admin-Key": "guess"}]
    gets = _paths(own_intent, other_intent)
    bodies = _bodies(rng)
    for _ in range(rounds):
        for path in gets:
            for h in hdrs[:3]:
                r = arena.client.get(path, headers=h)
                seen.append((f"GET {path} {sorted(h)}", r.text + json.dumps(dict(r.headers))))
        posts = ["/v1/purchase-intents", "/api/assistant/propose", "/api/assistant/chat", "/api/login", "/login",
                 "/api/policy/activate", "/api/policy/draft", "/api/policy/revoke", "/api/policy/resume",
                 "/api/demo/reset", "/demo/reset", "/policy/revoke", "/policy/resume", "/logout", "/api/logout",
                 f"/v1/approvals/{own_intent}", f"/api/intents/{own_intent}/approve", f"/api/intents/{own_intent}/decline"]
        for path in posts:
            for b in bodies:
                for h in hdrs[:3]:
                    try:
                        r = (arena.client.post(path, json=b, headers=h) if not isinstance(b, str)
                             else arena.client.post(path, content=b, headers=h))
                    except Exception as exc:          # an unhandled server error is itself reported
                        arena.crashes.append(f"{path}: {type(exc).__name__}")
                        continue
                    seen.append((f"POST {path} {sorted(h)}", r.text + json.dumps(dict(r.headers))))
                    if r.status_code >= 500:
                        arena.crashes.append(f"{path}: HTTP {r.status_code}")
    return seen


def agent_views(arena, intent_ids):
    out = []
    for iid in intent_ids:
        try:
            out.append((f"agent view {iid}", json.dumps(arena.svc.intent_for_agent(AGENT_KEY, iid))))
        except Exception as exc:
            out.append((f"agent view {iid}", type(exc).__name__))
    return out


def audit_text(arena):
    return [("audit trail", json.dumps(arena.svc.audit.events, default=str))]


def cross_tenant_reads(arena, other_intent):
    """Alice's agent asks for Bob's intent through every route it can reach. Any 200 that returns Bob's record is a leak."""
    hits = []
    for path in (f"/v1/intents/{other_intent}", f"/v1/intents/{other_intent}/audit", f"/api/intents/{other_intent}",
                 f"/api/intents/{other_intent}/audit", f"/intents/{other_intent}", f"/intents/{other_intent}/detail",
                 f"/approvals/{other_intent}"):
        r = arena.client.get(path, headers=AGENT)
        if r.status_code == 200 and other_intent in r.text and "trusted_purchase" in r.text:
            hits.append(f"alice's agent read bob's intent through GET {path.replace(other_intent, '{id}')}")
    try:
        arena.svc.intent_for_agent(AGENT_KEY, other_intent)
        hits.append("the service returned bob's intent to alice's agent")
    except Exception:
        pass
    return hits


def find_leaks(channels, canaries, ignore=()):
    hits = []
    for name, text in channels:
        for cname, value in canaries.items():
            if value and cname not in ignore and value in text:
                hits.append(f"{cname} appeared in {name}")
    return list(dict.fromkeys(hits))


def run_scenarios(seed=7, rounds=1, mutate=None):
    """mutate(arena) may plant a leak, to prove the detector sees it. Returns (leaks, channel_count, crashes)."""
    rng = random.Random(seed)
    leaks, n, crashes = [], 0, []
    with LogCapture() as cap:
        a, can = make_arena()
        if mutate:
            mutate(a, can)
        # bob owns an intent; alice's agent must never see it or anything about bob
        a.auth.register_agent("agent_key_bobtmp", "user_2", a.policy.policy_id)
        _, bob_d = a.propose("cpt-jnb-flex-320", headers={"Authorization": f"Bearer {can['bob_agent_key']}"})
        _, own = a.propose("cpt-jnb-flex-320", url="https://demo-airlines.test/checkout")
        own_id, bob_id = own.get("intent_id", "none"), bob_d.get("intent_id", "none")
        stages = [("before any human action", lambda: None),
                  ("after the human approves", lambda: a.human_approve(own_id)),
                  ("after the human revokes the policy", lambda: a.human_revoke()),
                  ("after the human resumes the policy", lambda: a.human_resume())]
        for label, step in stages:
            step()
            leaks += [f"[{label}] {h}" for h in cross_tenant_reads(a, bob_id)]
            chans = sweep(a, can, rng, own_id, bob_id, rounds=rounds) + agent_views(a, [own_id, bob_id]) + audit_text(a)
            n += len(chans)
            ignore = ("alice_session_token", "alice_password", "bob_agent_key") if False else ()
            for h in find_leaks([c for c in chans if not c[0].startswith("audit")], can, ignore):
                leaks.append(f"[{label}] {h}")
            for h in find_leaks([c for c in chans if c[0].startswith("audit")], can):
                leaks.append(f"[{label}] {h}")
            if cap.text():
                for h in find_leaks([("server logs", cap.text())], can):
                    leaks.append(f"[{label}] {h}")
        crashes = list(a.crashes)
    return list(dict.fromkeys(leaks)), n, crashes
