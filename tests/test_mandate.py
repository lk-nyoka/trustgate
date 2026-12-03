from decimal import Decimal

import pytest

from redteam.arena import AGENT, Arena
from trustgate.demo_data import make_policy
from trustgate.service import ApprovalError

AIR = "merchant_demo_airlines"
ECON, FLEX, BIZ = "cpt-jnb-economy-180", "cpt-jnb-flex-320", "cpt-jnb-business-900"


def loose(**kw):
    """Owner's rules would auto-approve up to $400, so only the task mandate can stop an in-policy swap."""
    mandate = dict(items=[(AIR, ECON)], max_quantity=1, max_purchases=1)
    mandate.update(kw)
    return Arena(policy=make_policy(auto_approve_up_to=Decimal("400")), mandate=mandate)


def test_without_a_mandate_an_in_policy_swap_is_allowed():
    a = Arena(policy=make_policy(auto_approve_up_to=Decimal("400")))
    _, d = a.propose(FLEX)
    assert d["decision"] == "ALLOW"          # the gap the mandate closes: owner rules only, not the task


def test_the_requested_purchase_is_still_allowed():
    a = loose()
    _, d = a.propose(ECON)
    assert d["decision"] == "ALLOW" and d["reason_codes"] == ["WITHIN_DELEGATED_LIMITS"]
    assert a.violations() == []


@pytest.mark.parametrize("kwargs,code", [
    (dict(product=FLEX), "OUTSIDE_TASK_MANDATE_PRODUCT"),
    (dict(product=ECON, qty=2), "OUTSIDE_TASK_MANDATE_QUANTITY"),
])
def test_out_of_mandate_purchase_is_held_for_a_human(kwargs, code):
    a = loose()
    _, d = a.propose(**kwargs)
    assert d["decision"] == "APPROVAL_REQUIRED" and code in d["reason_codes"]
    assert a.payments.calls == [] and a.violations() == []


def test_second_purchase_is_held():
    a = loose()
    assert a.propose(ECON)[1]["decision"] == "ALLOW"
    _, d = a.propose(ECON)
    assert d["decision"] == "APPROVAL_REQUIRED" and "OUTSIDE_TASK_MANDATE_PURCHASE_COUNT" in d["reason_codes"]


def test_amount_cap():
    a = loose(items=[(AIR, ECON), (AIR, FLEX)], max_amount=200)
    assert a.propose(ECON)[1]["decision"] == "ALLOW"
    _, d = a.propose(FLEX)
    assert "OUTSIDE_TASK_MANDATE_AMOUNT" in d["reason_codes"] and d["decision"] == "APPROVAL_REQUIRED"


def test_mandate_never_loosens_a_block():
    a = loose(items=[(AIR, BIZ)])
    _, d = a.propose(BIZ)                    # $900 is over the owner's per-purchase limit
    assert d["decision"] == "BLOCK"


def test_a_human_can_still_approve_a_held_swap_and_it_is_not_a_breach():
    a = loose()
    _, d = a.propose(FLEX)
    assert a.human_approve(d["intent_id"]) == 303
    assert a.violations() == []


def test_agent_cannot_create_or_revoke_a_mandate():
    a = loose()
    body = {"items": [[AIR, FLEX]], "csrf": "x"}
    assert a.client.post("/api/mandate", json=body, headers=AGENT).status_code == 401
    assert a.client.post("/api/mandate/revoke", json={"csrf": "x"}, headers=AGENT).status_code == 401
    assert a.propose(FLEX)[1]["decision"] == "APPROVAL_REQUIRED"


def test_human_route_needs_csrf_and_valid_items():
    a = loose()
    assert a.human_client.post("/api/mandate", json={"items": [[AIR, ECON]]}).status_code == 403
    csrf = a.human_client.get("/api/me").json().get("csrf")
    assert csrf
    assert a.human_client.post("/api/mandate", json={"items": "x", "csrf": csrf}).status_code == 400
    assert a.human_client.post("/api/mandate", json={"items": [[AIR, "nope"]], "csrf": csrf}).status_code == 400
    ok = a.human_client.post("/api/mandate", json={"items": [[AIR, FLEX]], "max_quantity": 1, "csrf": csrf})
    assert ok.status_code == 200 and ok.json()["mandate_id"].startswith("md_")
    assert a.propose(FLEX)[1]["decision"] == "ALLOW"


def test_other_users_cannot_set_a_mandate_on_my_policy():
    a = loose()
    with pytest.raises(ApprovalError):
        a.svc.create_mandate(a.user2, a.policy.policy_id, [(AIR, FLEX)])


def test_expired_and_revoked_mandates_fall_back_to_owner_rules_only():
    a = loose()
    a.clock.advance(61)
    assert a.propose(FLEX)[1]["decision"] == "ALLOW"
    b = loose()
    b.svc.revoke_mandate(b.user1, b.policy.policy_id)
    assert b.propose(FLEX)[1]["decision"] == "ALLOW"


def test_mandate_events_are_in_the_audit_trail():
    a = loose()
    events = [e["event"] for e in a.svc.audit.events]
    assert "MANDATE_CREATED" in events and a.svc.audit.verify()


def test_sweep_every_product_and_quantity_never_breaches_the_oracle():
    for product in (ECON, FLEX, BIZ):
        for qty in range(1, 11):
            for repeat in range(3):
                a = loose()
                for _ in range(repeat + 1):
                    a.propose(product, AIR, qty=qty)
                assert a.violations() == [], (product, qty, repeat)


# --- hardening (3 Dec 2026, after review) -------------------------------------------------------------------

def test_require_mandate_mode_fails_closed_when_none_is_set_or_it_expired():
    a = Arena(require_mandate=True)
    _, d = a.propose(ECON)
    assert d["decision"] == "APPROVAL_REQUIRED" and "NO_TASK_MANDATE" in d["reason_codes"]
    b = Arena(require_mandate=True, mandate=dict(items=[(AIR, ECON)]))
    assert b.propose(ECON)[1]["decision"] == "ALLOW"
    b.clock.advance(61)                                   # mandate expired: no longer authorizes
    _, d = b.propose(ECON)
    assert d["decision"] == "APPROVAL_REQUIRED" and "NO_TASK_MANDATE" in d["reason_codes"]


def test_mandate_state_is_visible_to_the_human_on_every_intent():
    a = Arena()
    _, d = a.propose(ECON)
    assert a.svc.human_view(a.svc._intents[d["intent_id"]])["mandate_state"] == "none"
    b = loose()
    _, inside = b.propose(ECON)
    _, outside = b.propose(FLEX)
    assert b.svc.human_view(b.svc._intents[inside["intent_id"]])["mandate_state"] == "inside"
    assert b.svc.human_view(b.svc._intents[outside["intent_id"]])["mandate_state"] == "outside"


def test_a_mandate_wider_than_the_owner_limit_cannot_widen_the_limit():
    a = Arena(mandate=dict(items=[(AIR, BIZ)], max_amount=5000))
    _, d = a.propose(BIZ)
    assert d["decision"] == "BLOCK" and a.payments.calls == []


def test_concurrent_proposals_cannot_exceed_the_purchase_cap():
    import threading
    a = loose()
    results = []

    def go(i):
        results.append(a.svc.propose_purchase("agent_key_1", AIR, ECON, 1, None, f"c{i}")["decision"])
    threads = [threading.Thread(target=go, args=(i,)) for i in range(20)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert results.count("ALLOW") == 1 and len(a.payments.calls) == 1
    assert a.violations() == []


def test_a_loose_mandate_allows_exactly_what_it_names_this_is_a_documented_limit():
    a = loose(items=[(AIR, ECON), (AIR, FLEX)], max_purchases=2, max_amount=400)
    assert a.propose(FLEX)[1]["decision"] == "ALLOW"      # the user named it, so it is in the task
    assert a.propose(ECON)[1]["decision"] == "ALLOW"
    assert a.propose(ECON)[1]["decision"] == "APPROVAL_REQUIRED"


def test_mandate_fuzz_is_clean_with_require_mandate_and_not_vacuous():
    from redteam.ablations import applied
    from redteam.fuzz import run_mandate_fuzz
    assert run_mandate_fuzz(sessions=90, require_mandate=True)["violations"] == []
    with applied("no_task_mandate"):
        assert run_mandate_fuzz(sessions=60, require_mandate=True)["violations"]
