from trustgate.redact import redact


def test_emails_cards_and_phones_are_masked_in_log_text():
    out = redact("user lindo@example.com paid with 4111 1111 1111 1111, call +27 60 352 6307")
    assert "@example.com" not in out and "4111" not in out and "352 6307" not in out
    assert "[EMAIL]" in out and "[CARD]" in out and "[PHONE]" in out


def test_non_card_numbers_and_prices_are_left_alone():
    out = redact("intent 1234567890123 amount 180.00 ZAR order 20261203")
    assert "1234567890123" in out and "180.00" in out and "20261203" in out


def test_known_limit_names_and_addresses_are_not_detected():
    assert "Jane Doe" in redact("traveller Jane Doe, 12 Main Road")  # documented gap
