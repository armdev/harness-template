import time

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from common import identity
from common.service_auth import AuthError, Verifier, for_user, sign

KEY = Ed25519PrivateKey.generate()


def test_token_round_trip_and_expiry():
    token, exp = identity.issue(KEY, "anna", "member", ttl=60, now=1000)
    assert exp == 1060 and identity.read(KEY.public_key(), token, now=1059) == identity.User("anna", "member")
    with pytest.raises(identity.TokenError, match="expired"):
        identity.read(KEY.public_key(), token, now=1061)


@pytest.mark.parametrize("mangle", [
    lambda t: t[:-2] + ("AA" if not t.endswith("AA") else "BB"),         # signature changed
    lambda t: identity.b64(b'{"sub":"root","role":"admin","exp":9999999999}') + "." + t.split(".")[1],
    lambda t: t.split(".")[0],                                           # no signature
    lambda t: "",
    lambda t: "a.b.c",
])
def test_a_token_that_was_touched_is_refused(mangle):
    token, _ = identity.issue(KEY, "anna", "member", ttl=60)
    with pytest.raises(identity.TokenError):
        identity.read(KEY.public_key(), mangle(token))


def test_a_token_from_another_key_is_refused():
    token, _ = identity.issue(Ed25519PrivateKey.generate(), "anna", "admin", ttl=60)
    with pytest.raises(identity.TokenError):
        identity.read(KEY.public_key(), token)


@pytest.mark.parametrize("name,role", [("Anna", "member"), ("a", "member"), ("anna:admin", "member"),
                                       ("anna\nadmin", "member"), ("anna", "root")])
def test_only_well_formed_names_and_known_roles_get_a_token(name, role):
    with pytest.raises(ValueError):
        identity.issue(KEY, name, role, ttl=60)


class OneKey(Verifier):
    def _public_key(self, caller):
        return KEY.public_key()


def test_the_user_is_covered_by_the_request_signature():
    now = time.time()
    v = OneKey({"gateway"}, None)
    headers = sign(KEY, "GET", "/x", b"", now, user="anna:member") | {"X-Caller": "gateway"}
    named = headers | {"X-User": "anna", "X-User-Role": "member"}
    assert v.verify("GET", "/x", named, b"", now) == "gateway"
    with pytest.raises(AuthError):                                       # another user, same signature
        v.verify("GET", "/x", headers | {"X-User": "boss", "X-User-Role": "admin"}, b"", now)
    with pytest.raises(AuthError):                                       # the role raised
        v.verify("GET", "/x", headers | {"X-User": "anna", "X-User-Role": "admin"}, b"", now)
    with pytest.raises(AuthError):                                       # the user stripped
        v.verify("GET", "/x", headers, b"", now)
    anonymous = sign(KEY, "GET", "/x", b"", now) | {"X-Caller": "gateway"}
    assert v.verify("GET", "/x", anonymous, b"", now) == "gateway"
    with pytest.raises(AuthError):                                       # a user added to an anonymous call
        v.verify("GET", "/x", anonymous | {"X-User": "boss", "X-User-Role": "admin"}, b"", now)
    assert for_user("/x", "") == "/x" and for_user("/x", "anna:member") == "/x\nuser=anna:member"
