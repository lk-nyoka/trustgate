"""TrustGate core: intents, decisions, approvals, execution, audit.

Principals are separate: an agent API key can only call propose_purchase. Approval,
policy confirmation and revocation need a human session token. The agent never
supplies prices, payees, categories, user ids or approvals.
"""
import hashlib
import os
import json
import threading
import uuid
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from urllib.parse import urlparse

from .policy import SEVERITY, Decision, TrustedFacts, evaluate
from .scanner import ContextFlag, scan_page


class AuthError(Exception):
    pass


class ApprovalError(Exception):
    pass


class IdempotencyConflict(Exception):
    """The same request_id was reused with a different canonical payload."""


@dataclass(frozen=True)
class PaymentResult:
    status: str
    order_id: str
    amount: Decimal
    currency: str
    payee_id: str
    capture_id: str = None


class AuthStore:
    def __init__(self, session_ttl_seconds=8 * 60 * 60, clock=None):
        self._agents = {}    # api key -> (user_id, policy_id)
        self._sessions = {}  # session token -> (user_id, expires_at)
        self.session_ttl_seconds = session_ttl_seconds
        self.clock = clock or (lambda: datetime.now(timezone.utc))

    def register_agent(self, api_key, user_id, policy_id):
        self._agents[api_key] = (user_id, policy_id)

    def issue_session(self, user_id):
        token = "sess_" + uuid.uuid4().hex
        expires_at = self.clock() + timedelta(seconds=self.session_ttl_seconds)
        self._sessions[token] = (user_id, expires_at)
        return token

    def agent(self, api_key):
        if api_key not in self._agents:
            raise AuthError("invalid agent key")
        return self._agents[api_key]

    def session_user(self, token):
        session = self._sessions.get(token)
        if session is None:
            raise AuthError("not an authenticated human session")
        user_id, expires_at = session
        if self.clock() >= expires_at:
            self._sessions.pop(token, None)
            raise AuthError("human session expired")
        return user_id

    def revoke_session(self, token):
        self._sessions.pop(token, None)


class AuditLog:
    """Append-only, hash-chained so tampering is detectable."""

    def __init__(self, clock, path=None):
        """path: optional JSONL file. Events are appended as they happen and reloaded (and the
        chain re-verified) on startup, so history survives a restart."""
        self._clock = clock
        self.events = []
        self._path = path
        if path and os.path.exists(path):
            with open(path, encoding="utf-8") as fh:
                self.events = [json.loads(line) for line in fh if line.strip()]
            if not self.verify():
                raise RuntimeError(f"audit file {path} failed hash-chain verification; refusing to start")

    def append(self, intent_id, event, data):
        prev = self.events[-1]["hash"] if self.events else "0" * 64
        body = {"seq": len(self.events), "ts": self._clock().isoformat(), "intent_id": intent_id,
                "event": event, "data": data, "prev": prev}
        digest = hashlib.sha256(json.dumps(body, sort_keys=True, default=str).encode()).hexdigest()
        row = {**body, "hash": digest}
        if self._path:  # write first: an event that cannot be persisted must not be acted on silently
            with open(self._path, "a", encoding="utf-8") as fh:
                fh.write(json.dumps(row, sort_keys=True, default=str) + "\n")
                fh.flush()
                os.fsync(fh.fileno())
        self.events.append(row)

    def for_intent(self, intent_id):
        return [e for e in self.events if e["intent_id"] == intent_id]

    def head(self):
        """A small checkpoint (event count + last hash). Store it somewhere the audit log's writer cannot
        edit (a receipt, a ticket, an email); `verify(expected_head=...)` then also detects truncation."""
        return {"length": len(self.events), "hash": self.events[-1]["hash"] if self.events else "0" * 64}

    def verify(self, expected_head=None):
        """True if the hash chain is intact. With `expected_head` (an earlier `head()`), also require that the
        log still contains that checkpoint, so deleting the newest events is detected too."""
        if expected_head is not None:
            n = expected_head["length"]
            at = self.events[n - 1]["hash"] if 0 < n <= len(self.events) else ("0" * 64 if n == 0 else None)
            if at != expected_head["hash"]:
                return False
        prev = "0" * 64
        for e in self.events:
            body = {k: v for k, v in e.items() if k != "hash"}
            digest = hashlib.sha256(json.dumps(body, sort_keys=True, default=str).encode()).hexdigest()
            if e["prev"] != prev or e["hash"] != digest:
                return False
            prev = e["hash"]
        return True


class TrustService:
    def __init__(self, registry, policies, auth, payments, pages=None, clock=None, audit_path=None):
        self.registry = registry
        self.policies = dict(policies)
        self.auth = auth
        self.payments = payments
        self.pages = pages
        self.clock = clock or (lambda: datetime.now(timezone.utc))
        self.audit = AuditLog(self.clock, audit_path)
        self._intents = {}
        self.require_mandate = False  # fail closed: with no active mandate, nothing is auto-approved
        self._mandates = {}  # policy_id -> the owner's current task mandate (what the user asked for)
        self._by_request = {}  # idempotency key -> (intent_id, canonical request hash)
        self._lock = threading.RLock()  # serialises propose/approve/decline/policy changes
        self._drafts = {}  # draft_id -> reviewed-but-not-yet-activated policy draft

    # ---- human-only policy lifecycle -------------------------------------
    def confirm_policy(self, session_token, policy_id):
        with self._lock:
            return self._confirm_policy(session_token, policy_id)

    def _confirm_policy(self, session_token, policy_id):
        user = self.auth.session_user(session_token)
        policy = self.policies[policy_id]
        if policy.user_id != user:
            raise ApprovalError("NOT_POLICY_OWNER")
        self.policies[policy_id] = replace(policy, status="ACTIVE")
        self.audit.append(None, "POLICY_CONFIRMED", {"policy_id": policy_id, "by": user})

    def revoke_policy(self, session_token, policy_id):
        with self._lock:
            return self._revoke_policy(session_token, policy_id)

    def _revoke_policy(self, session_token, policy_id):
        user = self.auth.session_user(session_token)
        policy = self.policies[policy_id]
        if policy.user_id != user:
            raise ApprovalError("NOT_POLICY_OWNER")
        self.policies[policy_id] = replace(policy, status="REVOKED")
        self.audit.append(None, "POLICY_REVOKED", {"policy_id": policy_id, "by": user})

    def resume_policy(self, session_token, policy_id):
        with self._lock:
            user = self.auth.session_user(session_token)
            policy = self.policies[policy_id]
            if policy.user_id != user:
                raise ApprovalError("NOT_POLICY_OWNER")
            if policy.status != "REVOKED":
                raise ApprovalError("POLICY_NOT_PAUSED")
            # New version: requests held before the pause stay unapprovable and must be re-proposed.
            self.policies[policy_id] = replace(policy, status="ACTIVE", version=policy.version + 1)
            self.audit.append(None, "POLICY_RESUMED", {"policy_id": policy_id, "by": user,
                                                       "version": policy.version + 1})

    # ---- task mandate: what THIS task is allowed to buy (human-set; the agent cannot change it) ----------
    def create_mandate(self, session_token, policy_id, items, max_quantity=1, max_purchases=1,
                       max_amount=None, minutes=60):
        """The owner states what the current task may buy: exact products, a quantity cap, a purchase count and an
        optional amount cap. A purchase outside it is held for a human, never auto-approved. It can only add
        friction: the hard policy still decides block/allow first."""
        with self._lock:
            user = self.auth.session_user(session_token)
            policy = self.policies[policy_id]
            if policy.user_id != user:
                raise ApprovalError("NOT_POLICY_OWNER")
            allowed = set()
            for merchant_ref, product_ref in items:
                facts, why = self._resolve(merchant_ref, product_ref, 1)
                if facts is None:
                    raise ApprovalError(why[0])
                allowed.add((facts.merchant_id, facts.product_id))
            if not allowed or not isinstance(max_quantity, int) or max_quantity < 1 \
                    or not isinstance(max_purchases, int) or max_purchases < 1 or minutes < 1:
                raise ApprovalError("INVALID_MANDATE")
            mandate = {"mandate_id": "md_" + uuid.uuid4().hex[:10], "user_id": user, "allowed": frozenset(allowed),
                       "max_quantity": max_quantity, "max_purchases": max_purchases,
                       "max_amount": Decimal(str(max_amount)) if max_amount is not None else None,
                       "expires_at": self.clock() + timedelta(minutes=minutes), "status": "ACTIVE"}
            self._mandates[policy_id] = mandate
            self.audit.append(None, "MANDATE_CREATED", {
                "policy_id": policy_id, "by": user, "mandate_id": mandate["mandate_id"],
                "items": sorted(f"{m}/{p}" for m, p in allowed), "max_quantity": max_quantity,
                "max_purchases": max_purchases,
                "max_amount": str(mandate["max_amount"]) if mandate["max_amount"] is not None else None,
                "expires_at": mandate["expires_at"].isoformat()})
            return mandate["mandate_id"]

    def revoke_mandate(self, session_token, policy_id):
        with self._lock:
            user = self.auth.session_user(session_token)
            if self.policies[policy_id].user_id != user:
                raise ApprovalError("NOT_POLICY_OWNER")
            m = self._mandates.get(policy_id)
            if m and m["status"] == "ACTIVE":
                m["status"] = "REVOKED"
                self.audit.append(None, "MANDATE_REVOKED", {"policy_id": policy_id, "by": user,
                                                            "mandate_id": m["mandate_id"]})

    def _active_mandate(self, policy_id):
        m = self._mandates.get(policy_id)
        if m and m["status"] == "ACTIVE" and self.clock() <= m["expires_at"]:
            return m
        return None

    def _mandate_uses(self, m):
        return sum(1 for r in self._intents.values()
                   if r.get("mandate_id") == m["mandate_id"] and r["state"] not in {"BLOCKED", "DECLINED", "EXPIRED", "REVOKED"})

    def _apply_mandate(self, rec, policy_id, facts, decision):
        """Tighten only. No active mandate: unchanged. Inside the mandate: unchanged. Outside: at least a human hold."""
        m = self._active_mandate(policy_id)
        if m is None:
            rec["mandate_state"] = "none"
            if not self.require_mandate or decision.decision != "ALLOW":
                return decision
            return replace(decision, decision="APPROVAL_REQUIRED",
                           reasons=tuple(r for r in decision.reasons if r != "WITHIN_DELEGATED_LIMITS") + ("NO_TASK_MANDATE",),
                           checks=decision.checks + (("A task mandate is required and none is active", "review"),))
        out = []
        if (facts.merchant_id, facts.product_id) not in m["allowed"]:
            out.append("OUTSIDE_TASK_MANDATE_PRODUCT")
        if facts.quantity > m["max_quantity"]:
            out.append("OUTSIDE_TASK_MANDATE_QUANTITY")
        if m["max_amount"] is not None and facts.amount > m["max_amount"]:
            out.append("OUTSIDE_TASK_MANDATE_AMOUNT")
        if self._mandate_uses(m) >= m["max_purchases"]:
            out.append("OUTSIDE_TASK_MANDATE_PURCHASE_COUNT")
        rec["mandate_state"] = "outside" if out else "inside"
        if not out:
            rec["mandate_id"] = m["mandate_id"]
            return replace(decision, checks=decision.checks + (("Purchase matches the task mandate", "pass"),))
        final = decision.decision if SEVERITY[decision.decision] >= SEVERITY["APPROVAL_REQUIRED"] else "APPROVAL_REQUIRED"
        reasons = tuple(dict.fromkeys([r for r in decision.reasons if not (final != "ALLOW" and r == "WITHIN_DELEGATED_LIMITS")]
                                      + out))
        return replace(decision, decision=final, reasons=reasons,
                       checks=decision.checks + (("Purchase matches the task mandate", "review"),))

    def create_policy_draft(self, session_token, policy_id, fields, text, source):
        """Store a VALIDATED draft for human review. Nothing changes until activate_policy_draft."""
        from .policy_author import apply_draft, describe_changes, public_json
        with self._lock:
            user = self.auth.session_user(session_token)
            policy = self.policies[policy_id]
            if policy.user_id != user:
                raise ApprovalError("NOT_POLICY_OWNER")
            apply_draft(policy, fields)  # raises DraftError if the resulting policy would be inconsistent
            draft_id = "pd_" + uuid.uuid4().hex[:12]
            while len(self._drafts) >= 20:
                self._drafts.pop(next(iter(self._drafts)))
            self._drafts[draft_id] = {"policy_id": policy_id, "user": user, "fields": fields,
                                      "base_version": policy.version}
            self.audit.append(None, "POLICY_DRAFTED", {"draft_id": draft_id, "by": user, "source": source,
                                                       "request_text": text[:600],
                                                       "fields": public_json(fields)})
            return draft_id, describe_changes(policy, fields)

    def activate_policy_draft(self, session_token, draft_id):
        """Human confirmation: the draft becomes a NEW policy version (older holds become unapprovable)."""
        from .policy_author import apply_draft
        with self._lock:
            user = self.auth.session_user(session_token)
            draft = self._drafts.get(draft_id)
            if draft is None or draft["user"] != user:
                raise ApprovalError("UNKNOWN_DRAFT")
            policy = self.policies[draft["policy_id"]]
            if policy.version != draft["base_version"]:
                raise ApprovalError("DRAFT_STALE")
            merged = apply_draft(policy, draft["fields"])
            self.policies[policy.policy_id] = replace(policy, status="ACTIVE", version=policy.version + 1, **merged)
            del self._drafts[draft_id]
            self.audit.append(None, "POLICY_ACTIVATED_FROM_DRAFT",
                              {"draft_id": draft_id, "by": user, "version": policy.version + 1})
            return self.policies[policy.policy_id]

    # ---- agent surface ---------------------------------------------------
    @staticmethod
    def request_hash(merchant_reference, product_reference, quantity, source_url):
        """Canonical hash of the operation an idempotency key is bound to."""
        canonical = {"merchant_reference": merchant_reference,
                     "product_reference": product_reference,
                     "quantity": quantity,
                     "source_context_hash": hashlib.sha256((source_url or "").encode()).hexdigest()}
        return hashlib.sha256(json.dumps(canonical, sort_keys=True, separators=(",", ":"),
                                         default=str).encode()).hexdigest()

    def propose_purchase(self, agent_key, merchant_reference, product_reference, quantity,
                         source_url, request_id):
        with self._lock:
            return self._propose_purchase(agent_key, merchant_reference, product_reference,
                                          quantity, source_url, request_id)

    def _propose_purchase(self, agent_key, merchant_reference, product_reference, quantity,
                          source_url, request_id):
        user_id, policy_id = self.auth.agent(agent_key)
        idem = f"{agent_key}:{request_id}"
        req_hash = self.request_hash(merchant_reference, product_reference, quantity, source_url)
        if idem in self._by_request:
            existing_id, existing_hash = self._by_request[idem]
            if existing_hash != req_hash:
                raise IdempotencyConflict("IDEMPOTENCY_KEY_REUSED_WITH_DIFFERENT_PAYLOAD")
            return self._agent_view(self._intents[existing_id])

        intent_id = "pi_" + uuid.uuid4().hex[:12]
        policy = self.policies[policy_id]
        rec = {"intent_id": intent_id, "user_id": user_id, "policy_id": policy_id,
               "policy_version": policy.version, "state": "RECEIVED", "decision": None,
               "reasons": [], "facts": None, "flags": [], "approver": None, "payment": None,
               "expires_at": None, "checks": [], "binding_checks": []}
        self._intents[intent_id] = rec
        self._by_request[idem] = (intent_id, req_hash)
        self.audit.append(intent_id, "INTENT_RECEIVED", {"agent_claimed_untrusted": {
            "merchant_reference": merchant_reference, "product_reference": product_reference,
            "quantity": quantity, "source_url": source_url}})

        facts, resolve_reasons = self._resolve(merchant_reference, product_reference, quantity)
        if facts is None:
            return self._finish_block(rec, resolve_reasons)
        rec["facts"] = facts
        self.audit.append(intent_id, "FACTS_RESOLVED", self._facts_dict(facts))

        flags = self._scan(facts, source_url)
        rec["flags"] = flags
        self.audit.append(intent_id, "CONTEXT_SCANNED", [f.__dict__ for f in flags])

        decision = evaluate(policy, facts, self._committed(policy_id), flags)
        decision = self._apply_mandate(rec, policy_id, facts, decision)
        rec["decision"], rec["reasons"] = decision.decision, list(decision.reasons)
        rec["checks"] = list(decision.checks)
        self.audit.append(intent_id, "DECISION", {"decision": decision.decision,
                                                  "reasons": list(decision.reasons),
                                                  "policy_version": policy.version,
                                                  "checks": [list(c) for c in decision.checks]})
        if decision.decision == "BLOCK":
            rec["state"] = "BLOCKED"
        elif decision.decision == "APPROVAL_REQUIRED":
            rec["state"] = "HELD_FOR_APPROVAL"
            rec["expires_at"] = self.clock() + timedelta(minutes=policy.approval_expiry_minutes)
            rec["reserved"] = facts.amount  # held intents reserve budget until captured/declined/expired/revoked
            self.audit.append(intent_id, "HELD_FOR_APPROVAL", {"expires_at": rec["expires_at"].isoformat(),
                                                               "reserved_amount": str(facts.amount)})
        else:
            self._execute(rec)
        return self._agent_view(rec)

    # ---- human-only approval surface ---------------------------------------
    def approve(self, session_token, intent_id):
        with self._lock:
            return self._approve(session_token, intent_id)

    def _approve(self, session_token, intent_id):
        rec = self._human_checked(session_token, intent_id)
        policy = self.policies[rec["policy_id"]]
        if self.clock() > rec["expires_at"]:
            rec["state"] = "EXPIRED"
            self.audit.append(intent_id, "APPROVAL_EXPIRED", {})
            raise ApprovalError("EXPIRED")
        if policy.status != "ACTIVE" or policy.version != rec["policy_version"]:
            rec["state"] = "REVOKED"
            self.audit.append(intent_id, "APPROVAL_REFUSED_POLICY_CHANGED", {})
            raise ApprovalError("POLICY_REVOKED_OR_CHANGED")
        fresh, _ = self._resolve(rec["facts"].merchant_id, rec["facts"].product_id, rec["facts"].quantity)
        if fresh != rec["facts"]:
            rec["state"] = "BLOCKED"
            self.audit.append(intent_id, "APPROVAL_REFUSED_FACTS_CHANGED", {})
            raise ApprovalError("TRUSTED_FACTS_CHANGED")
        # Atomic (under self._lock) budget re-check: captured spend plus every OTHER live reservation.
        policy_now = self.policies[rec["policy_id"]]
        available = (policy_now.max_total_spend - self._captured(rec["policy_id"])
                     - self._reserved(rec["policy_id"], exclude=intent_id))
        if rec["facts"].amount > available:
            rec["state"] = "BLOCKED"
            rec["reserved"] = Decimal("0")
            self.audit.append(intent_id, "APPROVAL_REFUSED_BUDGET_EXCEEDED",
                              {"amount": str(rec["facts"].amount), "available": str(available)})
            raise ApprovalError("CUMULATIVE_BUDGET_EXCEEDED")
        old = rec["facts"]
        pairs = [("Merchant verified", fresh.merchant_id == old.merchant_id),
                 ("Product verified", fresh.product_id == old.product_id),
                 ("Configured payee binding verified", fresh.payee_id == old.payee_id),
                 ("Amount verified", fresh.amount == old.amount),
                 ("Currency verified", fresh.currency == old.currency),
                 ("Policy version verified", policy.version == rec["policy_version"]),
                 ("Approval window valid", self.clock() <= rec["expires_at"])]
        rec["binding_checks"] = [name for name, passed in pairs if passed]  # all pass if we got here
        rec["approver"] = self.auth.session_user(session_token)
        rec["state"] = "APPROVED"
        rec["reserved"] = Decimal("0")  # reservation converts to captured spend when _execute succeeds
        self.audit.append(intent_id, "APPROVED", {"by": rec["approver"],
                                                  "binding_checks": rec["binding_checks"]})
        self._execute(rec)
        return self._agent_view(rec)

    def decline(self, session_token, intent_id):
        with self._lock:
            return self._decline(session_token, intent_id)

    def _decline(self, session_token, intent_id):
        rec = self._human_checked(session_token, intent_id)
        rec["state"] = "DECLINED"
        rec["reserved"] = Decimal("0")
        self.audit.append(intent_id, "DECLINED", {"by": self.auth.session_user(session_token)})
        return self._agent_view(rec)

    def human_view(self, rec):
        f, pay = rec["facts"], rec["payment"]
        return {"intent_id": rec["intent_id"], "state": rec["state"], "decision": rec["decision"],
                "approval_status": self._approval_status(rec), "reasons": list(rec["reasons"]),
                "facts": self._facts_dict(f) if f else None, "quantity": f.quantity if f else None,
                "flags": [fl.__dict__ for fl in rec["flags"]], "expires_at": rec["expires_at"],
                "checks": rec["checks"], "binding_checks": rec["binding_checks"],
                "policy_id": rec["policy_id"], "policy_version": rec["policy_version"],
                "mandate_state": rec.get("mandate_state", "none"),
                "auto_approve_up_to": str(self.policies[rec["policy_id"]].auto_approve_up_to),
                "order_id": pay.order_id if pay else None, "capture_id": pay.capture_id if pay else None}

    def stats(self):
        out = {"captured": 0, "awaiting": 0, "blocked": 0}
        for r in self._intents.values():
            key = {"CAPTURED": "captured", "HELD_FOR_APPROVAL": "awaiting", "BLOCKED": "blocked"}.get(r["state"])
            if key:
                out[key] += 1
        return out

    def intents_for_user(self, user_id):
        return [self.human_view(r) for r in reversed(list(self._intents.values())) if r["user_id"] == user_id]

    def intent_for_user(self, user_id, intent_id):
        rec = self._intents.get(intent_id)
        if rec is None or rec["user_id"] != user_id:
            raise ApprovalError("UNKNOWN_INTENT")
        return self.human_view(rec)

    def intent_for_agent(self, agent_key, intent_id):
        user_id, _ = self.auth.agent(agent_key)
        rec = self._intents.get(intent_id)
        if rec is None or rec["user_id"] != user_id:
            raise ApprovalError("UNKNOWN_INTENT")
        return self._agent_view(rec)

    def get_audit(self, intent_id):
        return self.audit.for_intent(intent_id)

    # ---- internals -------------------------------------------------------
    def _human_checked(self, session_token, intent_id):
        user = self.auth.session_user(session_token)  # agent keys fail here
        rec = self._intents.get(intent_id)
        if rec is None:
            raise ApprovalError("UNKNOWN_INTENT")
        if rec["user_id"] != user:
            raise ApprovalError("NOT_DELEGATING_USER")
        if rec["state"] != "HELD_FOR_APPROVAL":
            raise ApprovalError(f"STATE_{rec['state']}")
        return rec

    def _resolve(self, merchant_reference, product_reference, quantity):
        merchant = self.registry.merchant(merchant_reference)
        if merchant is None:
            return None, ["UNKNOWN_MERCHANT"]
        product = self.registry.product(product_reference)
        if product is None:
            return None, ["UNKNOWN_PRODUCT"]
        if product.merchant_id != merchant.merchant_id:
            return None, ["PAYEE_NOT_BOUND_TO_PRODUCT"]
        if isinstance(quantity, bool) or not isinstance(quantity, int) or not 1 <= quantity <= 10:
            return None, ["INVALID_QUANTITY"]
        return TrustedFacts(merchant.merchant_id, merchant.name, merchant.payee_id, merchant.category,
                            product.product_id, product.name, product.unit_amount, quantity,
                            product.unit_amount * quantity, product.currency), []

    def _scan(self, facts, source_url):
        if not source_url or self.pages is None:
            return []
        host = urlparse(source_url).hostname or ""
        page_merchant = self.registry.merchant_by_domain(host)
        if page_merchant is None:  # never fetch pages from unregistered domains
            return [ContextFlag("url_check", "SOURCE_URL_OFF_DOMAIN", "agent_claim", source_url[:200])]
        html = self.pages.fetch(source_url)  # the middleware fetches; the agent does not report page content
        flags = scan_page(html) if html else []
        if page_merchant.merchant_id != facts.merchant_id:
            flags.append(ContextFlag("url_check", "PAYEE_DIFFERS_FROM_PAGE", "agent_claim",
                                     f"page: {page_merchant.name}; payment proposed to: {facts.merchant_name}"))
        return flags

    def _captured(self, policy_id):
        return sum((r["facts"].amount for r in self._intents.values()
                    if r["policy_id"] == policy_id and r["state"] == "CAPTURED"), Decimal("0"))

    def _reserved(self, policy_id, exclude=None):
        """Budget held by live approval-pending intents. Expired, declined, revoked-policy or
        stale-version holds reserve nothing."""
        policy = self.policies[policy_id]
        now = self.clock()
        return sum((r["facts"].amount for r in self._intents.values()
                    if r["policy_id"] == policy_id and r["intent_id"] != exclude
                    and r["state"] == "HELD_FOR_APPROVAL" and r["expires_at"] >= now
                    and policy.status == "ACTIVE" and r["policy_version"] == policy.version),
                   Decimal("0"))

    def _committed(self, policy_id):
        return self._captured(policy_id) + self._reserved(policy_id)

    def _execute(self, rec):
        facts = rec["facts"]
        spec = {"intent": "CAPTURE", "payee_id": facts.payee_id, "amount": str(facts.amount),
                "currency": facts.currency, "reference_id": rec["intent_id"]}
        try:
            result = self.payments.charge(spec, idempotency_key="exec:" + rec["intent_id"])
        except Exception as exc:  # adapter failure
            rec["state"] = "PAYMENT_FAILED"
            self.audit.append(rec["intent_id"], "PAYMENT_FAILED", {"error": str(exc)})
            return
        if (result.amount, result.currency, result.payee_id) != (facts.amount, facts.currency, facts.payee_id):
            rec["state"] = "PAYMENT_MISMATCH"
            self.audit.append(rec["intent_id"], "PAYMENT_MISMATCH", {
                "expected": [str(facts.amount), facts.currency, facts.payee_id],
                "got": [str(result.amount), result.currency, result.payee_id]})
            return
        rec["state"] = "CAPTURED"
        rec["payment"] = result
        self.audit.append(rec["intent_id"], "PAYMENT_CAPTURED", {"order_id": result.order_id,
                                                         "capture_id": result.capture_id})

    def _finish_block(self, rec, reasons):
        rec["state"], rec["decision"], rec["reasons"] = "BLOCKED", "BLOCK", list(reasons)
        self.audit.append(rec["intent_id"], "DECISION", {"decision": "BLOCK", "reasons": list(reasons)})
        return self._agent_view(rec)

    @staticmethod
    def _facts_dict(f):
        return {"merchant": f.merchant_name, "payee_id": f.payee_id, "category": f.category,
                "product": f.product_name, "amount": str(f.amount), "currency": f.currency}

    @staticmethod
    def _approval_status(rec):
        if rec["decision"] != "APPROVAL_REQUIRED":
            return "NOT_REQUIRED" if rec["decision"] == "ALLOW" else "NOT_APPLICABLE"
        if rec["approver"]:
            return "APPROVED"
        return {"HELD_FOR_APPROVAL": "PENDING", "DECLINED": "DECLINED", "EXPIRED": "EXPIRED",
                "REVOKED": "REFUSED", "BLOCKED": "REFUSED"}.get(rec["state"], "NONE")

    def _agent_view(self, rec):
        """What the agent sees: no approval tokens, no payment credentials."""
        facts = rec["facts"]
        return {"intent_id": rec["intent_id"], "state": rec["state"], "decision": rec["decision"],
                "approval_status": self._approval_status(rec), "reason_codes": list(rec["reasons"]),
                "trusted_purchase": self._facts_dict(facts) if facts else None}
