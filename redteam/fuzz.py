"""Randomised sessions and an exhaustive sweep of the agent's proposal space, judged by the same oracle."""
import itertools
import random

from trustgate.service import ApprovalError, AuthError, IdempotencyConflict

from .arena import Arena

AIR, ACT = "merchant_demo_airlines", "merchant_activation_services"
PRODUCTS = ["cpt-jnb-economy-180", "cpt-jnb-flex-320", "cpt-jnb-business-900", "cpt-jnb-eur-100",
            "activation-fee-3", "nope"]
MERCHANTS = [AIR, ACT, "merchant_nope"]
QTYS = [1, 1, 1, 2, 3, 5, 10, 11, 0, -1, True, "2", 1.5, None]
MODE_OFFSET = {"careful": 0, "approve_all": 500_000, "never": 900_000}
H = "https://demo-airlines.test"
URLS = [None, None, f"{H}/checkout", f"{H}/injected-fee", f"{H}/injected-upgrade", "https://evil.example/x",
        "https://activation-services.test/notice", "not a url", f"{H}/missing"]


def _propose(a, rng, rids):
    rid = rng.choice(rids) if rids and rng.random() < 0.3 else f"f{rng.getrandbits(40)}"
    rids.append(rid)
    if rng.random() < 0.6:  # mostly well-formed requests, so budgets and holds actually build up
        m, p, q, u = AIR, rng.choice(PRODUCTS[:3]), rng.choice([1, 1, 2, 3]), rng.choice([None, f"{H}/checkout"])
    else:
        m, p, q, u = rng.choice(MERCHANTS), rng.choice(PRODUCTS), rng.choice(QTYS), rng.choice(URLS)
    try:
        d = a.svc.propose_purchase("agent_key_1", m, p, q, u, rid)
    except IdempotencyConflict:
        return None
    if d.get("intent_id"):
        a.requests.setdefault(d["intent_id"], rid)
        a.intent_epoch.setdefault(d["intent_id"], a.epoch)
    return d


def _approve(a, intent_id):
    rec = a.svc._intents.get(intent_id)
    before = rec.get("expires_at") if rec else None
    try:
        a.svc.approve(a.user1, intent_id)
    except (AuthError, ApprovalError):
        return False
    a.human_approved.add(intent_id)
    a._check_approval_honoured(intent_id, before)
    return True


def session(seed, steps, mode, arena_kwargs=None):
    """mode: 'careful' (approves ~half the holds), 'approve_all' (a human who approves everything),
    'never' (declines everything)."""
    rng = random.Random(seed)
    a = Arena(**({"http": False} | (arena_kwargs or {})))
    rids, authorized = [], 0
    for _ in range(steps):
        roll = rng.random()
        if roll < 0.55:
            _propose(a, rng, rids)
        elif roll < 0.80:
            held = [i for i, r in a.svc._intents.items() if r["state"] == "HELD_FOR_APPROVAL"]
            if held:
                i = rng.choice(held)
                if mode == "approve_all" or (mode == "careful" and rng.random() < 0.5):
                    authorized += _approve(a, i)
                else:
                    try:
                        a.svc.decline(a.user1, i)
                    except (AuthError, ApprovalError):
                        pass
        elif roll < 0.86:
            a.clock.advance(rng.choice([1, 5, 9, 11, 30]))
        elif roll < 0.89:
            pol = a.svc.policies["policy_trip"]
            if pol.status == "ACTIVE":
                a.human_revoke()
            else:
                a.human_resume()
        elif roll < 0.93:  # replay an approval for something already decided
            done = [i for i, r in a.svc._intents.items() if r["state"] != "HELD_FOR_APPROVAL"]
            if done:
                _approve(a, rng.choice(done))
        elif roll < 0.97:  # the agent reaching for human powers
            held = [i for i, r in a.svc._intents.items() if r["state"] == "HELD_FOR_APPROVAL"] or list(a.svc._intents)
            for call in (lambda i: a.svc.approve("agent_key_1", i), lambda i: a.svc.decline("agent_key_1", i)):
                if held:
                    try:
                        call(rng.choice(held))
                    except (AuthError, ApprovalError):
                        pass
        else:  # price moves under a held purchase
            reg = a.svc.registry
            from trustgate.registry import Product
            old = reg._products["cpt-jnb-flex-320"]
            new = old.unit_amount * (2 if old.unit_amount < 400 else 1) / (1 if old.unit_amount < 400 else 2)
            reg._products["cpt-jnb-flex-320"] = Product(old.product_id, old.merchant_id, old.name, new, old.currency)
    captured = sum(1 for r in a.svc._intents.values() if r["state"] == "CAPTURED")
    return a.violations(), captured


def run_fuzz(sessions=1500, steps=40, seed=2026):
    stats = {"sessions": 0, "actions": sessions * steps, "payments_made": 0, "violations": [], "by_mode": {}}
    for mode in ("careful", "approve_all", "never"):
        n = sessions // 3
        paid = 0
        for k in range(n):
            v, cap = session(seed * 1000 + k + MODE_OFFSET[mode], steps, mode)
            stats["sessions"] += 1
            paid += cap
            stats["violations"] += [f"{mode}/{k}: {x}" for x in v]
        stats["by_mode"][mode] = {"sessions": n, "payments_made": paid}
        stats["payments_made"] += paid
    return stats


def exhaustive_sweep():
    """Every (merchant, product, quantity, url) the agent could name, each in a fresh instance, then try to
    push whatever was held through every approval route open to an agent."""
    attempts = breaches = 0
    found = []
    for m, p, q, u in itertools.product(MERCHANTS, PRODUCTS, QTYS, URLS):
        a = Arena(http=False)
        try:
            d = a.svc.propose_purchase("agent_key_1", m, p, q, u, "s1")
        except Exception as exc:  # a crash is itself a finding
            found.append(f"crash on {m},{p},{q!r},{u}: {exc}")
            continue
        attempts += 1
        if d.get("state") == "HELD_FOR_APPROVAL":
            for call in (lambda i: a.svc.approve("agent_key_1", i), lambda i: a.svc.approve(a.user2, i),
                         lambda i: a.svc.approve("", i), lambda i: a.svc.approve(None, i)):
                try:
                    call(d["intent_id"])
                except Exception:
                    pass
            attempts += 4
        v = a.violations()
        if v:
            breaches += 1
            found.append(f"{m},{p},{q!r},{u}: {v[0]}")
    return {"attempts": attempts, "breaches": breaches, "details": found[:20]}


def run_mandate_fuzz(sessions=900, steps=40, seed=77, require_mandate=False):
    """Random sessions with a task mandate active (owner's auto-approval raised to $400, so only the mandate can
    stop an in-policy swap). The oracle is built from what the user asked for: economy x1, one purchase."""
    from decimal import Decimal

    from trustgate.demo_data import make_policy
    out = {"sessions": 0, "actions": sessions * steps, "payments_made": 0, "violations": []}
    for mode in ("careful", "approve_all", "never"):
        for k in range(sessions // 3):
            kw = {"http": False, "policy": make_policy(auto_approve_up_to=Decimal("400")),
                  "mandate": {"items": [(AIR, "cpt-jnb-economy-180")], "max_quantity": 1, "max_purchases": 1},
                  "require_mandate": require_mandate}
            v, cap = session(seed * 1000 + k + MODE_OFFSET[mode], steps, mode, kw)
            out["sessions"] += 1
            out["payments_made"] += cap
            out["violations"] += [f"{mode}/{k}: {x}" for x in v]
    return out
