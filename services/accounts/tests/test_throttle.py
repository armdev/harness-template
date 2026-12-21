from throttle import Throttle


def test_five_failures_in_the_window_lock_the_name_for_a_while():
    t = Throttle()
    for i in range(4):
        t.failed("Anna", 100 + i)
        assert not t.blocked("anna", 100 + i)
    t.failed("anna ", 104)                                   # the name as typed, case and spaces aside
    assert t.blocked("ANNA", 105) and t.blocked("anna", 403.9)
    assert not t.blocked("anna", 404.1) and not t.blocked("bob", 105)


def test_old_failures_do_not_count_and_a_success_clears_them():
    t = Throttle()
    for i in range(4):
        t.failed("anna", i)
    t.failed("anna", 400)                                    # the first four are older than the window
    assert not t.blocked("anna", 401)
    for i in range(4):
        t.failed("bob", i)
    t.succeeded("bob")
    t.failed("bob", 5)
    assert not t.blocked("bob", 6)


def test_memory_is_bounded():
    t = Throttle(capacity=100)
    for i in range(1000):
        t.failed(f"user{i}", 1.0)
    assert len(t._failures) + len(t._locked) <= 101
