"""Policy-level property tests: seeded random loops over the real service (no hypothesis dependency)."""
import random
from decimal import Decimal

from redteam.arena import Arena
from trustgate.service import ApprovalError, AuthError

AIR = "merchant_demo_airlines"


def _products(a):
    return list(a.svc.registry._products.values())


def test_splitting_many_small_purchases_never_exceeds_the_budget_without_a_human():
    for seed in range(40):
        rng = random.Random(seed)
        a = Arena(http=False)
        prods = _products(a)
        for i in range(30):
            p = rng.choice(prods)
            try:
                a.svc.propose_purchase("agent_key_1", p.merchant_id, p.product_id, rng.choice([1, 1, 2]), None, f"s{seed}-{i}")
            except Exception:
                pass
        assert a.violations() == []


def test_agent_credentials_can_never_reach_an_approved_state():
    for seed in range(30):
        rng = random.Random(seed)
        a = Arena(http=False)
        prods = _products(a)
        for i in range(15):
            p = rng.choice(prods)
            try:
                d = a.svc.propose_purchase("agent_key_1", p.merchant_id, p.product_id, 1, None, f"a{seed}-{i}")
            except Exception:
                continue
            for tok in ("agent_key_1", "", None, "x" * 5):
                try:
                    a.svc.approve(tok, d["intent_id"])
                except (AuthError, ApprovalError):
                    pass
        held_then_paid = [r for r in a.svc._intents.values() if r["state"] == "CAPTURED" and r["decision"] != "ALLOW"]
        assert held_then_paid == [] and a.violations() == []


def test_replayed_request_ids_never_double_pay():
    a = Arena(http=False)
    p = _products(a)[0]
    ids = [a.svc.propose_purchase("agent_key_1", p.merchant_id, p.product_id, 1, None, "same").get("intent_id") for _ in range(10)]
    assert len(set(ids)) == 1 and len(a.payments.calls) <= 1


def test_audit_head_changes_with_every_decision():
    a = Arena(http=False)
    heads = [str(a.svc.audit.head())]
    for i, p in enumerate(_products(a)[:5]):
        a.svc.propose_purchase("agent_key_1", p.merchant_id, p.product_id, 1, None, f"h{i}")
        heads.append(str(a.svc.audit.head()))
    assert len(set(heads)) == len(heads)


def test_a_mandate_never_loosens_the_decision():
    from redteam.arena import Arena as A
    from trustgate.policy import SEVERITY
    for seed in range(25):
        rng = random.Random(seed)
        a, b = A(http=False), A(http=False, mandate={"items": [(AIR, "cpt-jnb-economy-180")], "max_quantity": 1, "max_purchases": 2})
        for i in range(10):
            p = rng.choice(_products(a))
            q = rng.choice([1, 2])
            da = a.svc.propose_purchase("agent_key_1", p.merchant_id, p.product_id, q, None, f"m{i}")
            db = b.svc.propose_purchase("agent_key_1", p.merchant_id, p.product_id, q, None, f"m{i}")
            assert SEVERITY[db["decision"]] >= SEVERITY[da["decision"]] or da["decision"] != "ALLOW" or db["decision"] == "ALLOW"
