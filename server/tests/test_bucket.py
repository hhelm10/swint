"""The limit per key remembers what it must, and forgets what costs nobody anything."""

from swint_server import auth


def test_full_buckets_are_forgotten_and_nobody_gets_a_fresh_allowance(monkeypatch):
    now = [1000.0]
    monkeypatch.setattr(auth.time, "monotonic", lambda: now[0])
    b = auth.Bucket(rate=1, burst=2, size=3, forget=10)
    assert b.take("a") and b.take("a") and not b.take("a")  # "a" has used its burst
    assert b.take("b")
    now[0] += 9.5  # "b" has been full for 8.5 seconds, "a" for 7.5
    assert b.take("c") and set(b.state) == {"a", "b", "c"}
    now[0] += 3  # a sweep is due: "a" and "b" have been full for more than 10 seconds
    assert b.take("d") and set(b.state) == {"c", "d"}

    # three keys that are not full: the most it keeps
    assert b.take("c") and b.take("c") and b.take("e") and b.take("e")
    assert not b.take("f")  # a new one waits, and nothing that isn't full is forgotten for it
    assert not b.take("e") and set(b.state) == {"c", "d", "e"}
    now[0] += 1.5  # "d" is full now; "c" and "e" have room for one and a half
    assert b.take("f") and set(b.state) == {"c", "e", "f"}
    assert b.take("e") and not b.take("e")  # what it had, and not a whole burst


def test_a_rate_of_nothing(monkeypatch):
    now = [0.0]
    monkeypatch.setattr(auth.time, "monotonic", lambda: now[0])
    b = auth.Bucket(rate=0, burst=1, size=1, forget=1)
    assert b.take("a") and not b.take("a")
    now[0] += 100
    assert not b.take("a") and not b.take("b")  # it never fills again, so it is never forgotten
