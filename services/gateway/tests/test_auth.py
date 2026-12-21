import auth


def test_bearer():
    assert auth.bearer(None) is None and auth.bearer("") is None
    assert auth.bearer("Bearer abc.def") == "abc.def" and auth.bearer("bearer  abc ") == "abc"
    assert auth.bearer("Basic abc") == "" and auth.bearer("Bearer ") == ""      # sent, but not a usable token


def test_open_mode_never_asks_for_a_login():
    assert not auth.needs_login("/api/posts", False, required=False)


def test_required_mode_protects_the_api_but_not_login_docs_or_health():
    assert auth.needs_login("/api/posts", False, required=True)
    assert auth.needs_login("/api/agents/run", False, required=True)
    assert not auth.needs_login("/api/posts", True, required=True)
    for path in ("/api/auth/login", "/api/auth/me", "/healthz", "/metrics", "/docs", "/openapi.json", "/"):
        assert not auth.needs_login(path, False, required=True), path
    assert auth.needs_login("/api/auth/password", False, required=True)
    assert auth.needs_login("/api/users", False, required=True)
