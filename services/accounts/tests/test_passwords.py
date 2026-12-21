import passwords


def test_hash_and_verify():
    stored = passwords.hash_password("correct horse battery")
    assert stored.startswith("scrypt$16384$8$1$") and "correct" not in stored
    assert passwords.verify("correct horse battery", stored) and not passwords.verify("correct horse", stored)
    assert passwords.hash_password("correct horse battery") != stored            # a new salt every time


def test_malformed_hashes_never_match_or_raise():
    for stored in ("", "plain", "md5$x", "scrypt$a$b$c$d$e", "scrypt$16384$8$1$!!$!!"):
        assert passwords.verify("x", stored) is False


def test_password_rules():
    assert passwords.problem("short") and passwords.problem("x" * 201) and passwords.problem(None)
    assert passwords.problem("long enough") is None
