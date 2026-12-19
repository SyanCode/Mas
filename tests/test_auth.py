

def test_an_evicting_limiter_is_never_turned_off_by_a_flood_of_addresses(monkeypatch):
    from mas.auth import RateLimiter
    monkeypatch.setattr(RateLimiter, "MAX_KEYS", 50)
    closed, open_ = RateLimiter(2, 86400), RateLimiter(2, 86400, evict=True)
    for i in range(60):
        for lim in (closed, open_):
            if not lim.blocked(f"10.0.{i}.1"):
                lim.hit(f"10.0.{i}.1")
    assert closed.blocked("192.0.2.7")  # logins: a full table refuses newcomers
    assert not open_.blocked("192.0.2.7")  # a public counter keeps working for real visitors
    open_.hit("192.0.2.7")
    open_.hit("192.0.2.7")
    assert open_.blocked("192.0.2.7")  # and still limits each one
