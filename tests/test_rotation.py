import threading
import time

from mas.rotation import to_prune


def names(*stamps):
    return [f"shop-{s}.tar.gz" for s in stamps]


def test_a_burst_of_backups_never_pushes_out_the_previous_nights():
    nights = names(*(f"202612{d:02d}-030000" for d in range(11, 17)))  # the 6 nights before today
    burst = names(*(f"20261217-1000{i:02d}" for i in range(10)))  # today, 10 manual ones in a minute
    gone = to_prune(nights + burst, 7)
    assert not set(nights) & set(gone)  # every previous night still there: 7 days covered
    assert sorted(set(burst) - set(gone)) == sorted(burst)[-7:]  # only the oldest of the burst go


def test_plain_nightly_rotation_keeps_the_last_n():
    nights = names(*(f"202612{d:02d}-030000" for d in range(1, 13)))
    assert to_prune(nights, 7) == sorted(nights, reverse=True)[7:]
    assert to_prune(nights, 0) == [] and to_prune(["other.txt"], 1) == []


def test_concurrent_rescans_share_one_scan(monkeypatch):
    from mas import state
    calls = []

    def slow(host, config, db):
        calls.append(1)
        time.sleep(0.2)
        return object()
    monkeypatch.setattr(state, "run_scan", slow)
    st = state.Scanner.__new__(state.Scanner)
    st.host = st.config = st.db = None
    st._lock, st._result = threading.Lock(), None
    threads = [threading.Thread(target=st.refresh, args=(True,)) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert len(calls) <= 2
