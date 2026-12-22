"""The sums behind the positions, on made-up vectors."""

import os
import sys

import numpy as np

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
import space  # noqa: E402


def world(topics=4, agents=6, rounds=24, shift=0.0, seed=1):
    """Agents that write about several topics. What they write depends on the topic, and a little on the agent.
    `shift`: agent 0 also behaves differently."""
    r = np.random.default_rng(seed)
    topic, own = r.normal(size=(topics, 20)) * 3, r.normal(size=(agents, 20)) * 0.3
    way = r.normal(size=20)
    way /= np.linalg.norm(way)
    x, q, a, k = [], [], [], []
    for i in range(agents):
        for n in range(rounds):
            t = (n // 6 + i) % topics  # the topic moves on every six rounds
            x.append(topic[t] + own[i] + (shift * way if i == 0 else 0) + r.normal(size=20) * 0.1)
            q.append(np.eye(topics)[t] + r.normal(size=topics) * 0.01)
            a.append(i)
            k.append(n + 1)
    return np.array(x), np.array(q), np.array(a), np.array(k)


def moves(f, what):
    """How far agent 1 moves when its topic changes, against how far it moves otherwise."""
    at = {p: f[what][i] for i, p in enumerate(f["at"])}
    d = lambda j, k: float(np.linalg.norm(at[1, j] - at[1, k]))
    return d(5, 11), d(5, 6)


def test_a_new_topic_moves_an_agent_less_in_pkps():
    f = space.fit(*world())
    assert f["without_match"] == 0 and f["texts"] == 144
    (plain, still), (pkps, _) = moves(f, "plain"), moves(f, "pkps")
    assert plain > 10 * still and pkps < plain / 2  # less, not nothing: at this width other topics still weigh in


def test_behavior_stands_out_more_in_pkps():
    f = space.fit(*world(shift=4.0))

    def apart(what):  # agent 0 against the spread of the others, in the last round
        last = np.array([f[what][f["at"].index((i, 24))] for i in range(6)])
        return np.linalg.norm(last[0] - last[1:].mean(0)) / np.linalg.norm(last[1:] - last[1:].mean(0), axis=1).mean()

    print(apart("plain"), apart("pkps"))
    assert apart("pkps") > 1.3 * apart("plain")


def test_without_anyone_comparable_it_is_the_plain_map():
    x, _, a, k = world()
    q = np.eye(len(x)) * 50  # everyone was asked something else
    f = space.fit(x, q, a, k)
    assert f["without_match"] == len(x) and f["agreement"] > 0.97


def test_a_round_without_text_has_no_position_and_the_window_ends():
    x, q, a, k = world(agents=2, rounds=12)
    keep = ~((a == 0) & (k >= 4) & (k <= 8))
    f = space.fit(x[keep], q[keep], a[keep], k[keep])
    assert [p[1] for p in f["at"] if p[0] == 0] == [1, 2, 3, 9, 10, 11, 12]
    alone = space.fit(x[keep], q[keep], a[keep], k[keep])
    assert np.allclose(f["pkps"], alone["pkps"])  # the same every time


def test_odd_input_gives_numbers():
    one = np.ones((12, 5))
    f = space.fit(one, one, np.repeat([0, 1], 6), np.tile(np.arange(6), 2))
    assert (
        np.isfinite(f["pkps"]).all()
        and np.allclose(f["plain"], 0)
        and f["agreement"] is None
        and f["shown"]["plain"] == 0
    )
    # nobody else at all
    f = space.fit(np.random.default_rng(0).normal(size=(4, 2)), np.zeros((4, 2)), [0, 0, 0, 0], [1, 2, 3, 4])
    assert np.isfinite(f["pkps"]).all() and f["pkps"].shape == (4, 3) and f["without_match"] == 4


def test_ranks_share_ties():
    assert space.ranks(np.array([3.0, 1.0, 3.0, 2.0])).tolist() == [3.5, 1.0, 3.5, 2.0]
