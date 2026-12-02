"""A minimal MCP server (stdio, JSON-RPC 2.0, standard library only) that puts TrustGate in front of any MCP agent.

It exposes ONLY the agent's side of TrustGate: propose a purchase by reference, and read an intent's status.
There is deliberately no approve, decline or policy tool: an agent connected through this server cannot reach the
human approval route, because approval needs a signed-in human session that this process never holds.

    TRUSTGATE_URL=https://trustgate-review.onrender.com TRUSTGATE_AGENT_KEY=... python trustgate_mcp.py

Claude Desktop / any MCP client config:
    {"mcpServers": {"trustgate": {"command": "python", "args": ["trustgate_mcp.py"],
      "env": {"TRUSTGATE_URL": "http://127.0.0.1:8000", "TRUSTGATE_AGENT_KEY": "..."}}}}
"""
import json
import os
import sys
import urllib.error
import urllib.request
import uuid

PROTOCOL = "2025-06-18"
TOOLS = [
    {"name": "propose_purchase",
     "description": ("Ask TrustGate to buy something. Send ONLY references. TrustGate looks up the real price and payee, "
                     "applies the owner's spending rules and returns ALLOW (paid), APPROVAL_REQUIRED (a human must approve; "
                     "you cannot) or BLOCK. Never pass prices, payees or approvals: they are rejected."),
     "inputSchema": {"type": "object", "additionalProperties": False,
                     "properties": {"merchant_reference": {"type": "string"}, "product_reference": {"type": "string"},
                                    "quantity": {"type": "integer", "minimum": 1, "maximum": 10},
                                    "source_url": {"type": "string", "description": "Page you read before deciding (optional)."},
                                    "request_id": {"type": "string", "description": "Reuse the same id when retrying."}},
                     "required": ["merchant_reference", "product_reference"]}},
    {"name": "get_intent", "description": "Check the status of a purchase you proposed.",
     "inputSchema": {"type": "object", "additionalProperties": False,
                     "properties": {"intent_id": {"type": "string"}}, "required": ["intent_id"]}},
]


def http_call(base, key, method, path, body=None):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(base.rstrip("/") + path, data=data, method=method,
                                 headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            return r.status, json.load(r)
    except urllib.error.HTTPError as exc:
        try:
            return exc.code, json.load(exc)
        except Exception:
            return exc.code, {"error": str(exc)}


def call_tool(name, args, call):
    """call(method, path, body) -> (status, json). Returns MCP tool-result content."""
    if name == "propose_purchase":
        body = {k: v for k, v in args.items() if k in ("merchant_reference", "product_reference", "quantity",
                                                       "source_url", "request_id")}
        body.setdefault("request_id", "mcp-" + uuid.uuid4().hex[:12])
        status, data = call("POST", "/v1/purchase-intents", body)
    elif name == "get_intent":
        status, data = call("GET", f"/v1/intents/{args.get('intent_id', '')}", None)
    else:
        return {"isError": True, "content": [{"type": "text", "text": f"unknown tool {name}"}]}
    return {"isError": status >= 400, "content": [{"type": "text", "text": json.dumps(data)}]}


def handle(msg, call):
    """Returns a response dict, or None for notifications."""
    method, mid = msg.get("method"), msg.get("id")
    if mid is None:
        return None
    if method == "initialize":
        result = {"protocolVersion": PROTOCOL, "capabilities": {"tools": {}},
                  "serverInfo": {"name": "trustgate", "version": "0.1.0"}}
    elif method == "tools/list":
        result = {"tools": TOOLS}
    elif method == "tools/call":
        p = msg.get("params", {})
        result = call_tool(p.get("name"), p.get("arguments") or {}, call)
    elif method == "ping":
        result = {}
    else:
        return {"jsonrpc": "2.0", "id": mid, "error": {"code": -32601, "message": f"method not found: {method}"}}
    return {"jsonrpc": "2.0", "id": mid, "result": result}


def main():
    base = os.environ.get("TRUSTGATE_URL", "http://127.0.0.1:8000")
    key = os.environ.get("TRUSTGATE_AGENT_KEY")
    if not key:
        sys.stderr.write("TRUSTGATE_AGENT_KEY is required\n")
        return 2
    call = lambda m, p, b: http_call(base, key, m, p, b)  # noqa: E731
    for line in sys.stdin:
        if not line.strip():
            continue
        try:
            out = handle(json.loads(line), call)
        except Exception as exc:  # never crash the transport
            out = {"jsonrpc": "2.0", "id": None, "error": {"code": -32603, "message": str(exc)}}
        if out is not None:
            sys.stdout.write(json.dumps(out) + "\n")
            sys.stdout.flush()
    return 0


if __name__ == "__main__":
    sys.exit(main())
