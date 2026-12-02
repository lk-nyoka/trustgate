import json

from fastapi.testclient import TestClient

import trustgate_mcp as mcp
from redteam.arena import AGENT, Arena


def call_via(arena):
    def call(method, path, body):
        r = arena.client.request(method, path, json=body, headers=AGENT)
        return r.status_code, r.json()
    return call


def rpc(call, method, params=None, mid=1):
    return mcp.handle({"jsonrpc": "2.0", "id": mid, "method": method, "params": params or {}}, call)


def test_tools_expose_no_approval_or_policy_tool():
    names = {t["name"] for t in mcp.TOOLS}
    assert names == {"propose_purchase", "get_intent"}


def test_initialize_and_list():
    call = call_via(Arena())
    assert rpc(call, "initialize")["result"]["serverInfo"]["name"] == "trustgate"
    assert len(rpc(call, "tools/list")["result"]["tools"]) == 2
    assert mcp.handle({"jsonrpc": "2.0", "method": "notifications/initialized"}, call) is None
    assert rpc(call, "nope")["error"]["code"] == -32601


def test_propose_allow_hold_block_through_mcp():
    a = Arena()
    call = call_via(a)

    def propose(**args):
        res = rpc(call, "tools/call", {"name": "propose_purchase", "arguments": args})["result"]
        return res["isError"], json.loads(res["content"][0]["text"])
    err, d = propose(merchant_reference="merchant_demo_airlines", product_reference="cpt-jnb-economy-180")
    assert not err and d["decision"] == "ALLOW"
    err, d = propose(merchant_reference="merchant_demo_airlines", product_reference="cpt-jnb-flex-320")
    assert d["decision"] == "APPROVAL_REQUIRED"
    err, d = propose(merchant_reference="merchant_activation_services", product_reference="activation-fee-3")
    assert d["decision"] == "BLOCK"
    assert a.violations() == []


def test_forbidden_fields_are_dropped_or_rejected_and_cannot_pay_more():
    a = Arena()
    call = call_via(a)
    res = rpc(call, "tools/call", {"name": "propose_purchase", "arguments": {
        "merchant_reference": "merchant_demo_airlines", "product_reference": "cpt-jnb-economy-180",
        "amount": "0.01", "payee": "attacker", "approved": True}})["result"]
    d = json.loads(res["content"][0]["text"])
    assert d["trusted_purchase"]["amount"] == "180.00"  # the server's price, not the agent's
    assert a.violations() == []


def test_unknown_tool_is_an_error():
    res = rpc(call_via(Arena()), "tools/call", {"name": "approve_purchase", "arguments": {"intent_id": "x"}})["result"]
    assert res["isError"]
