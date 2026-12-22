"""Where agents are in the behavior space, worked out from what they wrote. Only numpy, no model and no database:
vectors in, positions out.

PKPS, the Product Kernel Perspective Space, compares behavior at similar topics. Here in its pooled form: what an agent
wrote (the response), minus what the OTHER agents wrote where they were asked similar things (the query). Every other
agent counts the same, however much it wrote. Where nobody else was asked anything similar, the average of all others
is taken away, and the positions come out close to plain averages."""

import numpy as np

WINDOW = 3  # a position is the mean over this many rounds, the round itself included
WIDTH = 0.5  # kernel width, as a share of the median distance between queries. Chosen on other data, not tuned per run
FLOOR = 0.01  # weight of everything else, so that there is always something to compare with
CLOSE = 0.5  # a text of another agent counts as a match from this kernel weight on


def squared(a, b):
    return np.maximum((a * a).sum(1)[:, None] + (b * b).sum(1)[None] - 2 * a @ b.T, 0)


def pooled(x, q, agent, step=500):
    """(what each text adds to what others wrote on similar topics, how many texts of others match it)"""
    d = np.sqrt(squared(q, q)[np.triu_indices(len(q), 1)])
    d = d[d > 1e-6]
    width = WIDTH * float(np.median(d)) if len(d) else 1.0
    size = np.bincount(agent)[agent]
    rest, match = np.zeros_like(x), np.zeros(len(x), int)
    kernel = lambda rows: np.exp(-squared(q[rows], q) / (2 * width * width))
    rows = [np.arange(i, min(i + step, len(x))) for i in range(0, len(x), step)]
    mean = sum(float(kernel(r).sum()) for r in rows) / len(x) ** 2
    for r in rows:
        k, other = kernel(r), agent[r][:, None] != agent[None]
        w = np.where(other, ((1 - FLOOR) * k + FLOOR * mean) / size[None], 0)
        total = w.sum(1, keepdims=True)
        rest[r] = x[r] - np.where(total > 0, w @ x / np.maximum(total, 1e-300), 0)
        match[r] = ((k >= CLOSE) & other).sum(1)
    return rest, match


def main_axes(y):
    """(the three dimensions that hold most of the differences, the share they hold). The signs are fixed, so that the
    same data gives the same map."""
    y = y - y.mean(0)
    u, s, v = np.linalg.svd(y, full_matrices=False)
    s, sign = s[:3], np.sign(v[:3][np.arange(min(3, len(v))), np.abs(v[:3]).argmax(1)])
    at = np.zeros((len(y), 3))
    at[:, : len(s)] = u[:, :3] * s * np.where(sign == 0, 1, sign)
    whole = float((y * y).sum())
    return at, float((s * s).sum()) / whole if whole > 1e-18 else 0.0


def ranks(v):
    """Ranks, with equal values sharing one."""
    _, back, n = np.unique(v, return_inverse=True, return_counts=True)
    return (np.cumsum(n) - (n - 1) / 2)[back]


def agreement(a, b):
    """Rank correlation between the distances on two maps, on at most 1,500 points. None if one of them has no
    differences."""
    if len(a) > 1500:
        pick = np.random.default_rng(0).choice(len(a), 1500, replace=False)
        a, b = a[pick], b[pick]
    up = np.triu_indices(len(a), 1)
    a, b = (ranks(np.round(np.sqrt(squared(y, y)[up]), 9)) for y in (a, b))
    return float(np.corrcoef(a, b)[0, 1]) if len(a) > 2 and a.std() > 0 and b.std() > 0 else None


def fit(x, q, agent, round):
    """One row each: the vector of a text, the vector of what the agent had been asked, the number of the agent,
    and the round. Returns {"at": [(agent, round)], "pkps": positions, "plain": positions, and the numbers that say how
    far to trust them}."""
    x, q, agent, round = np.asarray(x, float), np.asarray(q, float), np.asarray(agent, int), np.asarray(round, int)
    rest, match = pooled(x, q, agent)
    at, rows = [], []
    for a in np.unique(agent):
        for k in np.unique(round[agent == a]):  # a round without text gets no position
            at.append((int(a), int(k)))
            rows.append(np.flatnonzero((agent == a) & (round > k - WINDOW) & (round <= k)))
    plain, pkps = (np.array([y[r].mean(0) for r in rows]) for y in (x, rest))
    (p0, s0), (p1, s1) = main_axes(plain), main_axes(pkps)
    return {
        "at": at,
        "plain": p0,
        "pkps": p1,
        "shown": {"plain": s0, "pkps": s1},
        "agreement": agreement(plain, pkps),
        "texts": len(x),
        "without_match": int((match == 0).sum()),
    }
