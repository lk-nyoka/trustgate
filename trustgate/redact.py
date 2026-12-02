"""Log redaction: secrets never reach a log line, even if a future change prints a header or a cookie.

Two layers. Known secrets (agent keys, session tokens, the admin key) are masked by exact value when registered.
Credential-shaped text (Authorization headers, session cookies, key=value secrets) is masked by pattern, so a secret
nobody registered is still masked. This is defence in depth for logs; the primary control is that TrustGate does not
write secrets to logs in the first place (see leakcheck).
"""
import logging
import re

MASK = "[REDACTED]"
_PATTERNS = [
    re.compile(r"(?i)(authorization\s*[:=]\s*)(?:bearer|basic)\s+[^\s'\",;]+"),
    re.compile(r"(?i)\b(bearer)\s+[A-Za-z0-9._~+/=-]{8,}"),
    re.compile(r"(?i)\b((?:tm_session|session|csrf|api[_-]?key|agent[_-]?key|admin[_-]?key|token|secret|password|passwd|client[_-]?secret)"
               r"[\"']?\s*[=:]\s*[\"']?)[^\s'\",;&}\]]+"),
]
_known = set()


def register_secret(value):
    if value and len(str(value)) >= 6:
        _known.add(str(value))


def redact(text):
    text = str(text)
    for v in sorted(_known, key=len, reverse=True):
        text = text.replace(v, MASK)
    for p in _PATTERNS:
        text = p.sub(lambda m: (m.group(1) if m.lastindex and m.group(1).lower() != "bearer" else "Bearer ") + MASK, text)
    return text


class RedactingFilter(logging.Filter):
    def filter(self, record):
        try:
            record.msg = redact(record.getMessage())
            record.args = ()
        except Exception:
            record.msg, record.args = MASK, ()
        return True


def install_log_redaction(extra_loggers=("uvicorn", "uvicorn.access", "uvicorn.error", "fastapi")):
    """Attach the filter to every handler on the root and named loggers (idempotent)."""
    f = RedactingFilter()
    for name in ("",) + tuple(extra_loggers):
        lg = logging.getLogger(name)
        if not any(isinstance(x, RedactingFilter) for x in lg.filters):
            lg.addFilter(f)
        for h in lg.handlers:
            if not any(isinstance(x, RedactingFilter) for x in h.filters):
                h.addFilter(f)
