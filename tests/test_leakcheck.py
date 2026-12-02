import logging

from leakcheck.__main__ import redaction_checks, self_tests
from leakcheck.harness import run_scenarios
from trustgate.redact import MASK, redact, register_secret


def test_no_canary_leaks_and_no_server_errors():
    leaks, reads, crashes = run_scenarios(seed=0, rounds=1)
    assert reads > 1000
    assert leaks == []
    assert crashes == []


def test_detector_sees_planted_leaks():
    results = self_tests()
    assert results and all(r["ok"] for r in results), results


def test_redaction_masks_credential_shapes():
    secret = "SESSION-TOKEN-ABCDEF123456"
    for text in (f"Authorization: Bearer {secret}", f"tm_session={secret}; Path=/", f"api_key={secret}",
                 f"sent Bearer {secret} to server"):
        assert secret not in redact(text)
        assert MASK in redact(text)


def test_registered_secret_is_masked_anywhere():
    register_secret("ONLY-REGISTERED-SECRET-4242")
    assert "ONLY-REGISTERED-SECRET-4242" not in redact("note ONLY-REGISTERED-SECRET-4242 here")


def test_known_redaction_gap_is_documented_not_hidden():
    # a secret that is neither registered nor credential-shaped is not masked; docs/LEAK-TEST.md says so
    assert "PLAIN-UNREGISTERED-123456" in redact("note: PLAIN-UNREGISTERED-123456 seen")


def test_app_installs_log_redaction_filter():
    from redteam.arena import Arena
    Arena()
    assert any(f.__class__.__name__ == "RedactingFilter" for f in logging.getLogger().filters)


def test_login_rejects_malformed_bodies_without_a_server_error():
    from redteam.arena import Arena
    a = Arena()
    for kwargs in ({"content": "not json"}, {"json": [1, 2]}, {"json": "str"}, {"json": None},
                   {"json": {"username": 5, "password": ["x"]}}, {"json": {"username": "alice", "password": 12}}):
        assert a.client.post("/api/login", **kwargs).status_code in (400, 401)
