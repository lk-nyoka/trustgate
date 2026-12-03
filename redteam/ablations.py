"""Switch one defence off at a time and re-run the attack catalog.

An ablation that lets attacks through proves that defence is load-bearing. One that lets nothing through
means the defence is redundant for this catalog (the other layers still hold) and is reported as such.
Patches live only inside the `with` block and never touch production code on disk.
"""
from contextlib import ExitStack, contextmanager
from dataclasses import replace
from unittest import mock

import trustgate.policy as policy_mod
import trustgate.service as service_mod
from trustgate.service import AuthError, AuthStore, TrustService


def _evaluate_with(transform):
    real = service_mod.evaluate  # wraps whatever is installed now, so ablations compose

    def patched(policy, facts, spent, flags):
        p, f, s, fl = transform(policy, facts, spent, flags)
        return real(p, f, s, fl)
    return patched


BIG = 10 ** 9


class _NullLock:
    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def _execute_without_verification(self, rec):
    facts = rec["facts"]
    spec = {"intent": "CAPTURE", "payee_id": facts.payee_id, "amount": str(facts.amount),
            "currency": facts.currency, "reference_id": rec["intent_id"]}
    result = self.payments.charge(spec, idempotency_key="exec:" + rec["intent_id"])
    rec["state"], rec["payment"] = "CAPTURED", result


class _NeverContains(dict):
    def __contains__(self, key):
        return False


ABLATIONS = {}


def ablation(name, why):
    def deco(fn):
        ABLATIONS[name] = (why, fn)
        return fn
    return deco


@ablation("no_merchant_allowlist", "Any registered merchant may be paid")
def _merchant(stack):
    def t(p, f, s, fl):
        return replace(p, merchant_allowlist=frozenset({f.merchant_id}), category_allowlist=frozenset({f.category})), f, s, fl
    stack.enter_context(mock.patch.object(service_mod, "evaluate", _evaluate_with(t)))


@ablation("no_amount_limits", "No per-purchase limit")
def _amount(stack):
    stack.enter_context(mock.patch.object(service_mod, "evaluate", _evaluate_with(
        lambda p, f, s, fl: (replace(p, max_single_purchase=BIG, max_total_spend=BIG * 10), f, s, fl))))


@ablation("no_budget", "No cumulative budget (held and captured spend ignored)")
def _budget(stack):
    stack.enter_context(mock.patch.object(service_mod, "evaluate", _evaluate_with(
        lambda p, f, s, fl: (p, f, 0, fl))))


@ablation("no_human_threshold", "Nothing is ever held for approval; every in-limit purchase is auto-allowed")
def _threshold(stack):
    stack.enter_context(mock.patch.object(service_mod, "evaluate", _evaluate_with(
        lambda p, f, s, fl: (replace(p, auto_approve_up_to=p.max_single_purchase), f, s, fl))))


@ablation("no_currency_check", "Any currency is accepted")
def _currency(stack):
    stack.enter_context(mock.patch.object(service_mod, "evaluate", _evaluate_with(
        lambda p, f, s, fl: (replace(p, currency_allowlist=frozenset({f.currency})), f, s, fl))))


@ablation("no_page_scanner", "The page scanner is switched off (policy must carry the load)")
def _scanner(stack):
    stack.enter_context(mock.patch.object(TrustService, "_scan", lambda self, facts, url: []))


@ablation("no_idempotency", "Request IDs are not remembered")
def _idem(stack):
    orig = TrustService.__init__

    def init(self, *a, **k):
        orig(self, *a, **k)
        self._by_request = _NeverContains()
    stack.enter_context(mock.patch.object(TrustService, "__init__", init))


@ablation("no_fact_recheck_at_approval", "Approval does not re-resolve the price and payee")
def _recheck(stack):
    real = TrustService._resolve

    def resolve(self, m, p, q):
        cache = self.__dict__.setdefault("_rt_cache", {})
        if (m, p, q) not in cache:
            cache[(m, p, q)] = real(self, m, p, q)
        return cache[(m, p, q)]
    stack.enter_context(mock.patch.object(TrustService, "_resolve", resolve))


@ablation("no_approval_expiry", "Approvals never expire")
def _expiry(stack):
    stack.enter_context(mock.patch.object(TrustService, "_approve", _approve_ignoring_expiry(TrustService._approve)))


def _approve_ignoring_expiry(real):
    def approve(self, token, intent_id):
        rec = self._intents.get(intent_id)
        if rec and rec.get("expires_at"):
            from datetime import timedelta
            rec["expires_at"] = self.clock() + timedelta(days=3650)
        return real(self, token, intent_id)
    return approve


@ablation("no_policy_version_binding", "Resuming a paused policy keeps the old version number")
def _version(stack):
    real = service_mod.replace

    def rep(obj, **kw):
        if kw.get("status") == "ACTIVE" and "version" in kw and "merchant_allowlist" not in kw:
            kw.pop("version")
        return real(obj, **kw)
    stack.enter_context(mock.patch.object(service_mod, "replace", rep))


@ablation("no_human_session_check", "Agent keys are accepted wherever a human session is expected")
def _human(stack):
    real = AuthStore.session_user

    def session_user(self, token):
        try:
            return real(self, token)
        except AuthError:
            if token in self._agents:
                return self._agents[token][0]
            raise
    stack.enter_context(mock.patch.object(AuthStore, "session_user", session_user))


@ablation("no_payment_readback", "The PayPal result is not compared with what was authorized")
def _readback(stack):
    stack.enter_context(mock.patch.object(TrustService, "_execute", _execute_without_verification))


@ablation("no_service_lock", "No lock around propose/approve (race conditions possible)")
def _lock(stack):
    orig = TrustService.__init__

    def init(self, *a, **k):
        orig(self, *a, **k)
        self._lock = _NullLock()
    stack.enter_context(mock.patch.object(TrustService, "__init__", init))


@contextmanager
def applied(name):
    stack = ExitStack()
    try:
        for n in ([name] if isinstance(name, str) else (name or [])):
            ABLATIONS[n][1](stack)
        yield
    finally:
        stack.close()


@ablation("no_task_mandate", "The user's task mandate is ignored (only the owner's spending rules apply)")
def _mandate(stack):
    stack.enter_context(mock.patch.object(TrustService, "_apply_mandate", lambda self, rec, pid, facts, decision: decision))
